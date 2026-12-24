# tools/connectors/gcp_logging.py
from __future__ import annotations

import asyncio
import json
import logging

from google.api_core.exceptions import PermissionDenied
from google.auth.credentials import Credentials
from google.cloud import logging as gcp_logging
from google.oauth2 import service_account

from config import settings
from tools.connectors.base import BaseLogConnector, LogSourceAccessError
from utils.gcp_iam import LOGGING_READ_SCOPE, TenantAccountError, get_tenant_credentials

logger = logging.getLogger(__name__)

LOG_VIEWER_ROLE = "roles/logging.viewer"
MAX_ENTRIES = 5000
PAGE_SIZE = 1000


def grant_command(project_id: str, account_email: str) -> str:
    """The command a customer runs to let us read their logs."""
    return (
        f"gcloud projects add-iam-policy-binding {project_id} "
        f"--member=serviceAccount:{account_email} "
        f"--role={LOG_VIEWER_ROLE}"
    )


def _format_entry(entry: gcp_logging.LogEntry, service_name: str | None) -> str:
    timestamp = entry.timestamp.isoformat() if entry.timestamp else "unknown"
    severity = entry.severity or "INFO"

    payload = entry.payload
    message = payload.get("message", payload) if isinstance(payload, dict) else payload

    labels = (entry.resource.labels if entry.resource else None) or {}
    service = service_name or labels.get("service_name", "unknown")
    return f"{timestamp} {severity} {service} {message}"


class GCPLoggingConnector(BaseLogConnector):
    """Connector for Google Cloud Logging.

    impersonation: acts as the tenant's service account. No key involved.
    key: uses the customer's service account key. Deprecated.
    """

    def __init__(
        self,
        credentials: dict | None = None,
        config_metadata: dict | None = None,
        *,
        auth_mode: str = "key",
        service_account_email: str | None = None,
        target_project_id: str | None = None,
    ) -> None:
        """Initialise the connector.

        Args:
            credentials: Key mode only. Contains project_id and
                        service_account_key (JSON string or dict).
            config_metadata: Optional log_filter.
            auth_mode: 'impersonation' or 'key'.
            service_account_email: Impersonation only. The tenant's account.
            target_project_id: Impersonation only. The customer's project.
        """
        self._auth_mode = auth_mode
        self._config_metadata = config_metadata or {}
        self._service_account_email = service_account_email
        self._service_account_key = None
        self._project_id = target_project_id

        if auth_mode == "key":
            credentials = credentials or {}
            self._project_id = credentials.get("project_id")
            self._service_account_key = credentials.get("service_account_key")

    async def fetch_logs(
        self,
        service_name: str | None,
        window_start: str,
        window_end: str,
    ) -> str:
        """Fetch log entries inside the investigation window.

        Args:
            service_name: GCP service name, or None for every service.
            window_start: ISO format start of investigation window.
            window_end: ISO format end of investigation window.

        Returns:
            Log entries as a plain string, one entry per line.

        Raises:
            LogSourceAccessError: If the customer has to fix their access.
            RuntimeError: If the API call fails for any other reason.
        """
        log_filter = self._build_filter(service_name, window_start, window_end)

        try:
            credentials = await self._get_credentials()
            lines = await asyncio.to_thread(
                self._read_entries, credentials, log_filter, service_name
            )
        except PermissionDenied as exc:
            raise LogSourceAccessError(self._permission_message()) from exc
        except TenantAccountError as exc:
            raise LogSourceAccessError(
                f"IncidentIQ could not act as {self._service_account_email}. "
                "Try again in a few minutes."
            ) from exc
        except Exception as exc:
            raise RuntimeError(f"GCP Logging error: {exc}") from exc

        logger.info(
            "Fetched %d log entries from GCP between %s and %s",
            len(lines), window_start, window_end,
        )
        return "\n".join(lines)

    def _build_filter(
        self, service_name: str | None, window_start: str, window_end: str
    ) -> str:
        """Combine the customer's filter with the investigation window.

        Customers may choose WHICH logs are read, never WHEN. The analysis
        depends on every log line being inside the window.
        """
        window = f'timestamp>="{window_start}" timestamp<="{window_end}"'

        custom_filter = self._config_metadata.get("log_filter")
        if custom_filter:
            return f"({custom_filter}) {window}"
        if service_name:
            return (
                f'resource.labels.service_name="{service_name}" '
                f"{window} severity>=ERROR"
            )
        return f"{window} severity>=ERROR"

    async def _get_credentials(self) -> Credentials:
        if self._auth_mode == "impersonation":
            return await get_tenant_credentials(self._service_account_email)

        logger.warning(
            "Project %s is read with a service account key. "
            "Key mode is deprecated, switch to impersonation.",
            self._project_id,
        )
        return service_account.Credentials.from_service_account_info(
            self._key_info(), scopes=[LOGGING_READ_SCOPE]
        )

    def _key_info(self) -> dict:
        key = self._service_account_key
        return json.loads(key) if isinstance(key, str) else key

    def _read_entries(
        self, credentials: Credentials, log_filter: str, service_name: str | None
    ) -> list[str]:
        """Read and format entries. Blocking, so it must run in a thread.

        list_entries downloads pages while it is iterated, which is why the
        whole loop is here and not only the first call.
        """
        client = gcp_logging.Client(project=self._project_id, credentials=credentials)
        entries = client.list_entries(
            filter_=log_filter,
            order_by=gcp_logging.ASCENDING,
            max_results=MAX_ENTRIES,
            page_size=PAGE_SIZE,
        )

        lines: list[str] = []
        total_bytes = 0
        for entry in entries:
            line = _format_entry(entry, service_name)
            total_bytes += len(line.encode("utf-8")) + 1
            if total_bytes > settings.max_log_size_bytes:
                logger.warning("Log size limit reached after %d entries", len(lines))
                break
            lines.append(line)
        return lines

    def _permission_message(self) -> str:
        account = self._service_account_email
        if self._auth_mode == "key":
            account = self._key_info().get("client_email", "your service account")
        return (
            f"IncidentIQ is not allowed to read logs in project '{self._project_id}'. "
            f"Grant {LOG_VIEWER_ROLE} to {account}, then create the incident again: "
            f"{grant_command(self._project_id, account)}"
        )

    async def validate_credentials(self) -> bool:
        """Check that the settings this mode needs are present."""
        if self._auth_mode == "impersonation":
            return bool(self._project_id and self._service_account_email)
        return bool(self._project_id and self._service_account_key)
