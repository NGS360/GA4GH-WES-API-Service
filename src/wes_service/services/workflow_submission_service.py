"""Service layer for workflow submission operations."""

import boto3
import json
import logging
import os
import re
import httpx
from botocore.exceptions import BotoCoreError, ClientError
from abc import ABC, abstractmethod

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import attributes

from src.wes_service.config import get_settings
from src.wes_service.db.models import WorkflowRun, WorkflowState

logger = logging.getLogger(__name__)

NGS360_FILE_URI_SCHEME = "ngs360://"
INLINE_PARAMETERS_MAX_BYTES = 256000 * 0.9


class WorkflowSubmissionService(ABC):
    """Abstract base class for workflow submission services."""

    @abstractmethod
    async def submit_workflow(
        self,
        run: WorkflowRun,
        db: AsyncSession,
        auth_token: str | None = None,
    ) -> dict:
        """
        Submit workflow for execution.

        Args:
            run: WorkflowRun to submit
            db: Database session for logging errors
            auth_token: Bearer token from the incoming caller. Forwarded on
                any outbound NGS360 reads so the requests are attributed to
                the actual user rather than being anonymous.

        Returns:
            Response containing execution details (e.g., omics_run_id)

        Raises:
            RuntimeError: If submission fails
        """
        pass

    @abstractmethod
    async def cancel_omics_run(self, wes_run_id: str, omics_run_id: str) -> None:
        """
        Request cancellation of an in-flight run on the underlying engine.

        Args:
            wes_run_id: GA4GH WES run ID (for logging / correlation)
            omics_run_id: Engine-side run ID to cancel
        """
        pass


class LambdaWorkflowSubmissionService(WorkflowSubmissionService):
    """Workflow submission service using AWS Lambda."""

    def __init__(self):
        """Initialize Lambda workflow submission service."""
        # Initialize Lambda client for workflow submission using environment variables
        lambda_region = os.environ.get('LAMBDA_REGION', 'us-east-1')
        self.lambda_client = boto3.client('lambda', region_name=lambda_region)
        self.s3_client = boto3.client('s3', region_name=lambda_region)

        # Get Lambda function name from environment variable
        self.lambda_function_name = os.environ.get('LAMBDA_FUNCTION_NAME')

        # Get NGS360 API URL from settings (same pattern as omics.py)
        settings = get_settings()
        self.ngs360_api_url = settings.ngs360_api_url

    def _ngs360_headers(self, auth_token: str | None) -> dict[str, str]:
        """
        Build headers for outbound NGS360 calls. Includes an
        Authorization: Bearer header when a caller token is available so
        NGS360 can attribute the request to the actual user.
        """
        headers = {
            "X-Client-Application": "ngs360-ga4gh",
            "User-Agent": "ngs360-ga4gh/1.0",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        return headers

    async def submit_workflow(
        self,
        run_request: WorkflowRun,
        db: AsyncSession,
        auth_token: str | None = None,
    ):
        """
        Submit workflow to Lambda function for Omics execution.

        Args:
            run_request: WorkflowRun to submit
            db: Database session for logging errors
            auth_token: Caller's bearer token, forwarded to NGS360 on
                outbound workflow/file lookups.
        """
        # Get engine_id from NGS360 API using the workflow_url as the workflow ID
        try:
            workflow_engine_id, resolved_version = await self._get_engine_id_from_ngs360(
                run_request.workflow_url, auth_token=auth_token
            )
        except RuntimeError as e:
            error_msg = (
                f"Failed to retrieve engine_id from NGS360 API for workflow "
                f"{run_request.workflow_url}: {str(e)}"
            )
            logger.error(error_msg)
            run_request.state = WorkflowState.SYSTEM_ERROR
            run_request.system_logs = (run_request.system_logs or []) + [error_msg]
            attributes.flag_modified(run_request, "state")
            attributes.flag_modified(run_request, "system_logs")
            await db.commit()
            return

        # Record which workflow and version the submitted version UUID stands
        # for, so the run says what ran without a lookup against NGS360.
        if resolved_version:
            run_request.resolved_workflow_version = resolved_version
            attributes.flag_modified(run_request, "resolved_workflow_version")
            await db.commit()

        # Resolve any ngs360://<file-id> values in workflow_params to their s3:// URIs
        try:
            resolved_params = await self._resolve_file_ids_in_params(
                run_request.workflow_params or {}, auth_token=auth_token
            )
        except RuntimeError as e:
            error_msg = f"Failed to resolve NGS360 file in workflow_params: {str(e)}"
            logger.error(error_msg)
            run_request.state = WorkflowState.SYSTEM_ERROR
            run_request.system_logs = (run_request.system_logs or []) + [error_msg]
            attributes.flag_modified(run_request, "state")
            attributes.flag_modified(run_request, "system_logs")
            await db.commit()
            return

        settings = get_settings()
        # Rename ProjectId -> Project on the outgoing tags so the Omics run
        # is tagged with the AWS cost-tracking tag key. DB storage keeps
        # ProjectId.
        outgoing_tags = dict(run_request.tags or {})
        if 'ProjectId' in outgoing_tags:
            outgoing_tags['Project'] = outgoing_tags.pop('ProjectId')

        # Prepare Lambda payload
        lambda_payload = {
            'action': 'submit_workflow',
            'source': 'ga4ghwes',
            'wes_run_id': run_request.id,
            'workflow_id': workflow_engine_id,
            'workflow_version': (
                run_request.workflow_params.get('workflow_version')
                if run_request.workflow_params else None
            ),
            'workflow_type': run_request.workflow_type,
            'workflow_engine_parameters': run_request.workflow_engine_parameters or {},
            'tags': {
                **outgoing_tags,
                'WESRunId': run_request.id,
                'callback_url': (
                    f"{settings.client_origin}{settings.api_prefix}"
                    "/internal/callbacks/omics-state-change"
                ),
            }
        }

        # Send parameters inline when small, or stage them in S3 and send a
        # parametersUri when not. Exactly one of the two keys is set, never
        # both; do not add a default here.
        parameters_bytes = json.dumps(resolved_params, separators=(',', ':')).encode('utf-8')
        parameters_size = len(parameters_bytes)
        if parameters_size > INLINE_PARAMETERS_MAX_BYTES:
            try:
                lambda_payload['parametersUri'] = await self._write_parameters_file(
                    parameters_bytes, outgoing_tags['Project'], run_request.id
                )
            except RuntimeError as e:
                error_msg = f"Failed to write workflow_params into json file: {str(e)}"
                logger.error(error_msg)
                run_request.state = WorkflowState.SYSTEM_ERROR
                run_request.system_logs = (run_request.system_logs or []) + [error_msg]
                attributes.flag_modified(run_request, "state")
                attributes.flag_modified(run_request, "system_logs")
                await db.commit()
                return
        else:
            lambda_payload['parameters'] = resolved_params

        logger.info(
            f"Lambda payload for run {run_request.id}: "
            f"{json.dumps(lambda_payload, default=str)}"
        )

        # Call Lambda function asynchronously
        response = self.lambda_client.invoke(
                FunctionName=self.lambda_function_name,
                InvocationType='Event',
                Payload=json.dumps(lambda_payload)
        )
        logger.info(f"Lambda invocation response from {self.lambda_function_name}: {response}")

    async def cancel_omics_run(self, wes_run_id: str, omics_run_id: str) -> None:
        """
        Request cancellation of an in-flight Omics run via the same Lambda
        used for submission.

        Fire-and-forget: the HTTP cancel response is not held up by Omics
        CancelRun latency. The run is already CANCELING in the WES DB; the
        move to CANCELED happens when Omics emits its CANCELLED run status
        change event back through the callback endpoint.
        """
        lambda_payload = {
            'action': 'cancel_omics_run',
            'source': 'ga4ghwes',
            'wes_run_id': wes_run_id,
            'omics_run_id': omics_run_id,
        }

        logger.info(
            f"Lambda cancel payload for wes_run_id={wes_run_id}: "
            f"{json.dumps(lambda_payload, default=str)}"
        )

        response = self.lambda_client.invoke(
                FunctionName=self.lambda_function_name,
                InvocationType='Event',
                Payload=json.dumps(lambda_payload)
        )
        logger.info(f"Lambda invocation response from {self.lambda_function_name}: {response}")

    async def _get_engine_id_from_ngs360(
        self, workflow_url: str, auth_token: str | None = None
    ) -> tuple[str, str | None]:
        """
        Query NGS360 API to get the engine_id for a given workflow URL.

        Args:
            workflow_url: The workflow URL(NGS360 workflow version UUID)
            auth_token: Caller's bearer token, forwarded on the NGS360 lookup.

        Returns:
            (engine_id, resolved_version) — the workflow id on the requested
            engine, and the human-readable "{workflow_id}:{version}" the
            version UUID stands for, or None if NGS360 omitted either field.

        Raises:
            RuntimeError: If API call fails or workflow_engine_id not found
        """
        workflow_data = await self._fetch_workflow_from_api(
            workflow_url, auth_token=auth_token
        )

        workflow_engine_id = workflow_data.get("external_engine_workflow_id")
        if not workflow_engine_id:
            raise RuntimeError(
                f"NGS360 workflow version {workflow_url} has no "
                f"external_engine_workflow_id: it is not registered on an "
                f"execution engine"
            )

        resolved_version = self._format_resolved_version(workflow_data)

        logger.info(
            f"Successfully retrieved workflow_engine_id "
            f"'{workflow_engine_id}' (resolved version '{resolved_version}') "
            f"for workflow {workflow_url}"
        )
        return workflow_engine_id, resolved_version

    @staticmethod
    def _format_resolved_version(workflow_data: dict) -> str | None:
        """
        Build the readable "{workflow_id}:{version}" record of which workflow
        version ran, from an NGS360 workflow version payload.

        The submitted workflow_url is an opaque version UUID, so without this
        neither `GET /runs/{id}` nor the stored run says which workflow, or
        which version of it, the run used.

        Returns None when NGS360 omits either field: this is provenance, and
        a missing label must not fail a run that is otherwise submittable.
        """
        workflow_id = workflow_data.get("workflow_id")
        version = workflow_data.get("version")
        if not workflow_id or version is None:
            logger.warning(
                f"NGS360 workflow version payload is missing workflow_id or "
                f"version; cannot record resolved_workflow_version "
                f"(workflow_id={workflow_id!r}, version={version!r})"
            )
            return None
        return f"{workflow_id}:{version}"

    async def _resolve_file_ids_in_params(self, params, auth_token: str | None = None):
        """
        Recursively walk workflow_params and replace any ngs360://<file-id>
        string with the resolved s3:// URI from the NGS360 API.

        Non-string values, and strings not starting with ngs360://, are
        returned unchanged. A per-call cache avoids re-fetching the same
        file id when it appears multiple times.

        The caller's bearer token, if any, is forwarded on each NGS360
        file lookup.
        """
        cache: dict[str, str] = {}

        async def resolve(value):
            if isinstance(value, str) and value.startswith(NGS360_FILE_URI_SCHEME):
                if value not in cache:
                    file_id = value[len(NGS360_FILE_URI_SCHEME):].strip("/")
                    cache[value] = await self._get_s3_uri_from_ngs360(
                        file_id, auth_token=auth_token
                    )
                return cache[value]
            if isinstance(value, dict):
                return {k: await resolve(v) for k, v in value.items()}
            if isinstance(value, list):
                return [await resolve(v) for v in value]
            return value

        return await resolve(params)

    async def _write_parameters_file(
        self, params_bytes: bytes, project_id: str, wes_run_id: str
    ) -> str:
        """
        Stage run parameters as a JSON object in S3 and return its s3:// URI.

        Used when the parameters are too large to send inline: HealthOmics
        caps inline `parameters` at 256,000 bytes. Above the threshold the
        parameters travel as a `parametersUri` that Omics reads directly,
        so neither limit applies.
        """
        bucket = get_settings().s3_bucket_name
        if not bucket:
            raise RuntimeError(
                "Cannot stage run parameters: S3_BUCKET_NAME is not configured"
            )

        safe_project_id = re.sub(r'[^A-Za-z0-9._-]', '_', str(project_id))[:128]
        safe_wes_run_id = re.sub(r'[^A-Za-z0-9._-]', '_', str(wes_run_id))[:128]
        key = f"Project/{safe_project_id}/run-parameters/{safe_wes_run_id}.json"

        put_kwargs = {
            'Bucket': bucket,
            'Key': key,
            'Body': params_bytes,
            'ContentType': 'application/json',
            'ServerSideEncryption': 'AES256',
        }
        try:
            self.s3_client.put_object(**put_kwargs)
        except (ClientError, BotoCoreError) as exc:
            # boto3 raises ClientError/BotoCoreError, not RuntimeError. Without
            # this the caller's handler never fires and the failure escapes to
            # the route's catch-all, which returns 200 and leaves the run
            # stranded in QUEUED.
            raise RuntimeError(
                f"Failed to stage run parameters to s3://{bucket}/{key}: {exc}"
            ) from exc

        logger.info(
            f"Staged {len(params_bytes)} bytes of run parameters for "
            f"{wes_run_id} to s3://{bucket}/{key}"
        )
        return f"s3://{bucket}/{key}"

    async def _get_s3_uri_from_ngs360(
        self, file_id: str, auth_token: str | None = None
    ) -> str:
        """
        Query NGS360 API to get the s3:// URI for a given file id.

        Args:
            file_id: The NGS360 file id (UUID string).
            auth_token: Caller's bearer token, forwarded on the NGS360 request.

        Returns:
            The s3:// URI backing the file.

        Raises:
            RuntimeError: If the API call fails, the file is not found, or
                the file is not backed by s3.
        """
        api_url = f"{self.ngs360_api_url}/api/v1/files/{file_id}"
        logger.info(f"Querying NGS360 API for file {file_id}: {api_url}")

        async with httpx.AsyncClient() as client:
            response = await client.get(api_url, headers=self._ngs360_headers(auth_token))

        if response.status_code == 404:
            raise RuntimeError(f"NGS360 file '{file_id}' not found")
        if response.status_code != 200:
            # Try to extract the FastAPI-style {"detail": "..."} message so we
            # don't dump raw JSON into the run's system_logs.
            detail = response.text
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                # Body wasn't JSON — keep the raw text already in `detail`.
                pass
            raise RuntimeError(
                f"NGS360 API error ({response.status_code}) "
                f"for file '{file_id}': {detail}"
            )

        file_data = response.json()
        uri = file_data.get("uri")
        if not uri or not uri.startswith("s3://"):
            raise RuntimeError(
                f"NGS360 file '{file_id}' is not backed by S3 (uri='{uri}')"
            )

        logger.info(f"Resolved ngs360://{file_id} -> {uri}")
        return uri

    async def _fetch_workflow_from_api(
        self, workflow_version_id: str, auth_token: str | None = None
    ) -> dict:
        """
        Fetch workflow data from NGS360 API.

        Args:
            workflow_version_id: The NGS360 workflow version ID
            auth_token: Caller's bearer token, forwarded on the NGS360 request.

        Returns:
            The workflow version payload (NGS360 `WorkflowVersionPublic`),
            which carries `external_engine_workflow_id`, `workflow_id` and
            `version`.

        Raises:
            RuntimeError: If API call fails
        """
        api_url = f"{self.ngs360_api_url}/api/v1/workflows/versions/{workflow_version_id}"
        logger.info(f"Querying NGS360 API for workflow {workflow_version_id}: {api_url}")

        async with httpx.AsyncClient() as client:
            response = await client.get(api_url, headers=self._ngs360_headers(auth_token))

        if response.status_code != 200:
            raise RuntimeError(
                f"NGS360 API returned status {response.status_code}: {response.text}"
            )
        return response.json()
