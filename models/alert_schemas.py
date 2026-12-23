# models/alert_schemas.py
"""Cloud Monitoring webhook payload, schema version 1.2.

https://cloud.google.com/monitoring/support/notification-options
Google may leave out or empty most fields, so only incident_id is required.
"""
from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

MAX_TEXT_LENGTH = 2000

# Label that names the failing service, by kind of resource. First match wins.
SERVICE_LABELS = (
    "service_name",
    "container_name",
    "function_name",
    "job_name",
    "module_id",
)


def _clean(value: Any) -> Any:
    """Trim long text and drop NUL characters, which Postgres cannot store."""
    if isinstance(value, str):
        return value.replace("\x00", "")[:MAX_TEXT_LENGTH]
    return value


def _clean_labels(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {_clean(str(key)): _clean(str(item)) for key, item in value.items()}


Text = Annotated[str | None, BeforeValidator(_clean)]
Labels = Annotated[dict[str, str], BeforeValidator(_clean_labels)]


class _AlertModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AlertResource(_AlertModel):
    type: Text = None
    labels: Labels = Field(default_factory=dict)


class AlertMetadata(_AlertModel):
    user_labels: Labels = Field(default_factory=dict)


class AlertIncident(_AlertModel):
    incident_id: Annotated[
        str, BeforeValidator(_clean), Field(min_length=1, max_length=255)
    ]
    state: Text = None
    policy_name: Text = None
    condition_name: Text = None
    started_at: int | None = None
    summary: Text = None
    url: Text = None
    resource: AlertResource | None = None
    metadata: AlertMetadata | None = None

    def description(self) -> str:
        """Describe the alert the way an engineer would report it."""
        title = self.policy_name or self.condition_name or "Cloud Monitoring alert"
        return f"{title}: {self.summary}" if self.summary else title

    def affected_services(self) -> list[str] | None:
        labels = self.resource.labels if self.resource else {}
        for label in SERVICE_LABELS:
            if labels.get(label):
                return [labels[label]]
        return None


class AlertPayload(_AlertModel):
    version: Text = None
    incident: AlertIncident


class AlertResponse(BaseModel):
    """status is accepted, duplicate, skipped (over a limit) or ignored."""

    status: str
    incident_id: str | None = None
    reason: str | None = None
