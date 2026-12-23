# models/management_schemas.py
from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, HttpUrl, Field, field_validator, model_validator
from typing import Annotated, Any, Literal, Self
# POST /management/notifications
VALID_NOTIFICATION_TYPES = {"slack", "pagerduty"}

# https://cloud.google.com/resource-manager/docs/creating-managing-projects
GcpProjectId = Annotated[
    str,
    Field(
        pattern=r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$",
        description="Google Cloud project ID",
        examples=["acme-prod"],
    ),
]
LogFilter = Annotated[
    str,
    Field(
        min_length=1,
        max_length=2000,
        description="Cloud Logging filter that selects which logs to read",
        examples=['resource.type="cloud_run_revision" severity>=ERROR'],
    ),
]


# POST /management/log-source
class LogSourceRequest(BaseModel):
    """Request body for configuring a log source connector.

    auth_mode "impersonation" (GCP only) needs target_project_id and never
    takes credentials. auth_mode "key" needs credentials.
    """

    source_type: Literal["gcp", "aws", "datadog", "manual"] = Field(
        ...,
        description='Log source type. "gcp_logging" is accepted for "gcp".',
    )
    auth_mode: Literal["impersonation", "key"] = "key"
    target_project_id: GcpProjectId | None = None
    log_filter: LogFilter | None = None
    credentials: dict | None = Field(
        default=None,
        description="Key mode only — stored in Secret Manager",
        examples=[{"api_key": "...", "app_key": "..."}],
    )
    config_metadata: dict | None = Field(
        default=None,
        description="Non-sensitive configuration like the service name",
        examples=[{"service_name": "auth-service"}],
    )

    @field_validator("source_type", mode="before")
    @classmethod
    def accept_gcp_logging(cls, value: Any) -> Any:
        return "gcp" if value == "gcp_logging" else value

    @model_validator(mode="after")
    def check_auth_mode(self) -> Self:
        if self.auth_mode == "key":
            if self.target_project_id is not None:
                raise ValueError("target_project_id is only used with impersonation")
            return self

        if self.source_type != "gcp":
            raise ValueError("impersonation is only available for gcp")
        if self.target_project_id is None:
            raise ValueError("impersonation needs target_project_id")
        if self.credentials is not None:
            raise ValueError("impersonation does not accept credentials")
        return self

    @field_validator("config_metadata")
    @classmethod
    def validate_service_name(cls, value: dict | None) -> dict | None:
        """Reject service names containing query-syntax metacharacters.

        service_name is interpolated directly into GCP and Datadog filter
        expressions. Restricting it to a conservative character set closes
        the injection path at the point of configuration rather than in
        each connector.

        Args:
            value: The config_metadata dict, or None.

        Returns:
            The validated dict unchanged.

        Raises:
            ValueError: If service_name contains disallowed characters.
        """
        if not value:
            return value

        service_name = value.get("service_name")
        if service_name is None:
            return value

        if not isinstance(service_name, str):
            raise ValueError("service_name must be a string")

        if not re.fullmatch(r"[A-Za-z0-9._\-/]{1,128}", service_name):
            raise ValueError(
                "service_name may only contain letters, digits, and the "
                "characters . _ - / (max 128 chars)"
            )

        return value


class LogSourceResponse(BaseModel):
    """Response returned after configuring a log source."""

    organisation_id: str
    source_type: str
    auth_mode: str
    deprecated: bool = Field(
        default=False,
        description="True for GCP with a service account key: use impersonation",
    )
    target_project_id: str | None = None
    secret_name: str | None
    message: str


# GET /management/gcp/connection-info
class GcpConnectionInfoResponse(BaseModel):
    """What a customer needs to grant us read access to their logs."""

    service_account_email: str
    role: str
    gcloud_command: str
    terraform_snippet: str


# POST /management/log-source/test
class LogSourceTestRequest(BaseModel):
    """Request body for testing access before saving a log source."""

    target_project_id: GcpProjectId
    log_filter: LogFilter | None = None


class LogSourceTestResponse(BaseModel):
    """Either ok with a sample count, or a code with a message and a fix."""

    ok: bool
    sample_count: int | None = None
    code: (
        Literal[
            "permission_denied",
            "project_not_found",
            "api_disabled",
            "sa_not_ready",
            "timeout",
            "invalid_filter",
        ]
        | None
    ) = None
    message: str | None = None
    fix: str | None = None



# POST /management/webhook
class WebhookRequest(BaseModel):
    """Request body for configuring a webhook delivery endpoint."""

    url: HttpUrl = Field(
        ...,
        description="URL to POST RCA reports to when analysis completes",
        examples=["https://your-system.com/rca-webhook"]
    )
    secret: str = Field(
        ...,
        min_length=16,
        description="Signing secret for HMAC-SHA256 webhook verification",
        examples=["your-webhook-signing-secret"]
    )
    @field_validator("url")
    @classmethod
    def validate_url_not_internal(cls, value: HttpUrl) -> HttpUrl:
        """Reject webhook URLs that are obviously internal at config time.

        This is a fast, synchronous pre-check — https scheme and literal
        private/loopback/link-local IPs. Full DNS-based SSRF validation
        runs again at delivery time in deliver_webhook.

        Args:
            value: The parsed webhook URL.

        Returns:
            The URL unchanged if it passes.

        Raises:
            ValueError: If the URL uses a non-https scheme or a literal
                internal IP address.
        """
        import ipaddress

        url_str = str(value)
        if not url_str.startswith("https://"):
            raise ValueError("Webhook URL must use https")

        host = value.host
        if host:
            try:
                ip = ipaddress.ip_address(host)
                if (ip.is_private or ip.is_loopback or
                        ip.is_link_local or ip.is_reserved):
                    raise ValueError(
                        "Webhook URL must not point to an internal IP address"
                    )
            except ValueError as e:
                # Re-raise our own message; a plain hostname lands here too
                # (not a literal IP) and is fine — it's checked at delivery.
                if "internal IP" in str(e):
                    raise
        return value


class WebhookResponse(BaseModel):
    """Response returned after configuring a webhook."""

    organisation_id: str
    webhook_url: str
    message: str



# GET /management/organisations/me
class OrganisationDetailsResponse(BaseModel):
    """Current organisation details and configuration status."""

    organisation_id: str
    name: str
    admin_email: str | None
    log_source_type: str | None
    log_source_auth_mode: str | None = None
    log_source_target_project_id: str | None = None
    webhook_configured: bool
    slack_configured: bool = False
    slack_last_notified_at: datetime | None = None
    slack_last_status: str | None = None
    pagerduty_configured: bool = False
    pagerduty_last_notified_at: datetime | None = None
    pagerduty_last_status: str | None = None
    default_github_repo_url: str | None = None
    created_at: datetime


# PATCH /management/organisation
class UpdateOrganisationRequest(BaseModel):
    """Fields that are left out stay unchanged. null clears the value."""

    default_github_repo_url: (
        Annotated[
            str,
            Field(
                max_length=200,
                pattern=r"^https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+$",
                description="Repository for incidents that do not name one",
                examples=["https://github.com/acme/checkout"],
            ),
        ]
        | None
    ) = None


class OrganisationSettingsResponse(BaseModel):
    """Organisation settings an owner can change."""

    organisation_id: str
    default_github_repo_url: str | None


# /management/ingest
class IngestSettingsResponse(BaseModel):
    """Where Cloud Monitoring sends alerts, and the token's status."""

    ingest_url: str
    username: str
    has_token: bool
    token_prefix: str | None
    created_at: datetime | None
    last_used_at: datetime | None


class RotateIngestTokenRequest(BaseModel):
    """Optional request body for rotating the ingest token."""

    revoke_previous: bool = Field(
        default=False,
        description="Stop the old token right away. Use it if the token leaked",
    )


class RotateIngestTokenResponse(BaseModel):
    """The new token, shown exactly once."""

    token: str
    token_prefix: str
    created_at: datetime
    previous_token_valid_until: datetime | None
    ingest_url: str
    username: str
    gcloud_command: str


class NotificationRequest(BaseModel):
    """Request body for configuring a Slack or PagerDuty notification channel.

    One organisation can have both channels configured simultaneously.
    Credentials are stored in Secret Manager — never in the database.

    Slack requires:
        credentials: {"webhook_url": "https://hooks.slack.com/services/..."}
        config_metadata: {"channel": "#incidents"}  (informational only)

    PagerDuty requires:
        credentials: {"routing_key": "<32-char hex integration key>"}
        config_metadata: {"service_name": "Auth Service"}  (used in alert title)
    """

    notification_type: str = Field(
        ...,
        description="Notification channel type",
        examples=["slack", "pagerduty"],
    )
    credentials: dict = Field(
        ...,
        description="Channel credentials — stored in Secret Manager",
        examples=[
            {"webhook_url": "https://hooks.slack.com/services/T.../B.../..."},
            {"routing_key": "abc123...32chars"},
        ],
    )
    config_metadata: dict | None = Field(
        default=None,
        description="Non-sensitive config like channel name or service label",
        examples=[
            {"channel": "#incidents"},
            {"service_name": "Auth Service"},
        ],
    )

    @field_validator("notification_type")
    @classmethod
    def validate_notification_type(cls, value: str) -> str:
        """Reject unknown notification types.

        Args:
            value: The notification_type string from the request.

        Returns:
            The validated type, lowercased for consistency.

        Raises:
            ValueError: If the type is not slack or pagerduty.
        """
        normalised = value.lower().strip()
        if normalised not in VALID_NOTIFICATION_TYPES:
            raise ValueError(
                f"notification_type must be one of: "
                f"{', '.join(sorted(VALID_NOTIFICATION_TYPES))}. "
                f"Got: {value!r}"
            )
        return normalised

    @field_validator("credentials")
    @classmethod
    def validate_credentials(cls, value: dict, info: Any) -> dict:
        """Validate credentials shape against the notification type.

        Slack must supply webhook_url (a Slack hooks.slack.com URL).
        PagerDuty must supply routing_key (32 hex characters).

        Args:
            value: The credentials dict.
            info: Pydantic validation info — gives access to other fields.

        Returns:
            The validated credentials dict unchanged.

        Raises:
            ValueError: If required credential fields are missing or malformed.
        """
        notification_type = (info.data or {}).get("notification_type")

        if notification_type == "slack":
            webhook_url = value.get("webhook_url", "")
            if not webhook_url:
                raise ValueError(
                    "Slack credentials must include webhook_url"
                )
            if not str(webhook_url).startswith("https://hooks.slack.com/"):
                raise ValueError(
                    "webhook_url must be a Slack incoming webhook URL "
                    "(starts with https://hooks.slack.com/)"
                )

        elif notification_type == "pagerduty":
            routing_key = value.get("routing_key", "")
            if not routing_key:
                raise ValueError(
                    "PagerDuty credentials must include routing_key"
                )
            if not re.fullmatch(r"[a-f0-9]{32}", routing_key.lower()):
                raise ValueError(
                    "routing_key must be a 32-character hex string "
                    "(found in PagerDuty → Service → Integrations → Events API v2)"
                )

        return value


class NotificationResponse(BaseModel):
    """Response returned after configuring a notification channel."""

    organisation_id: str
    notification_type: str
    secret_name: str
    message: str


class NotificationStatusResponse(BaseModel):
    """Current notification configuration for an organisation."""

    slack_configured: bool
    pagerduty_configured: bool
    slack_last_notified_at: datetime | None = None
    slack_last_status: str | None = None
    pagerduty_last_notified_at: datetime | None = None
    pagerduty_last_status: str | None = None    

# /me endpoints (Firebase users)
class MeUser(BaseModel):
    """The signed-in person, as stored in the users table."""

    id: str
    email: str
    email_verified: bool
    role: str


class MeOrganisation(BaseModel):
    """The organisation the signed-in person belongs to."""

    id: str
    name: str


class MeResponse(BaseModel):
    """Response for GET /me and POST /me/organisation.

    organisation is null until the user creates (or later, joins) one.
    """

    user: MeUser
    organisation: MeOrganisation | None


class CreateOrganisationRequest(BaseModel):
    """Request body for POST /me/organisation."""

    name: str = Field(
        ...,
        min_length=2,
        max_length=255,
        description="Organisation display name",
        examples=["Acme Corp SRE Team"],
    )

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        """Trim spaces so '  Acme  ' and 'Acme' are stored the same way."""
        value = value.strip()
        if len(value) < 2:
            raise ValueError("name must be at least 2 characters")
        return value    

# /management/api-keys
class APIKeySummary(BaseModel):
    """One API key as listed to its organisation. Never includes the hash."""

    id: str
    name: str
    key_prefix: str
    created_at: datetime
    last_used_at: datetime | None
    is_active: bool


class CreateAPIKeyRequest(BaseModel):
    """Request body for POST /management/api-keys."""

    name: str = Field(
        ...,
        min_length=1,
        max_length=100,
        description="A label to tell keys apart, e.g. where the key is used",
        examples=["CI pipeline"],
    )

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class CreateAPIKeyResponse(APIKeySummary):
    """The new key. api_key is the raw key, shown exactly once."""

    api_key: str    