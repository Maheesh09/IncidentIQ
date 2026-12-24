# models/incident.py
from __future__ import annotations

import datetime
import uuid

from sqlalchemy import ARRAY, BigInteger, Boolean, Integer, String, Text, ForeignKey, Index, func, text, UniqueConstraint, CheckConstraint, DateTime
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from database import Base
from sqlalchemy.orm import validates

ORGANISATIONS_ID = "organisations.id"
INCIDENTS_ID = "incidents.id"


class Incident(Base):
    """ORM model for the incidents table.

    Represents a single production incident submitted for RCA analysis.
    Status transitions: pending -> queued -> processing -> completed | failed
    An alert over an analysis limit is stored as skipped.

    Alert-triggered incidents carry the alert's own id in external_incident_id,
    which is unique per organisation so a repeated alert is stored once.
    """

    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String(30), primary_key=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    github_repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    reported_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    severity: Mapped[str | None] = mapped_column(String(20), nullable=True)
    incident_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    affected_services: Mapped[list | None] = mapped_column(
        ARRAY(Text), nullable=True
    )
    investigation_window: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True
    )
    started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    analysis_duration_seconds: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=True,
        index=True,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    triggered_by: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="manual"
    )
    external_incident_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    alert_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "triggered_by IN ('manual', 'alert')", name="ck_incidents_triggered_by"
        ),
        # Postgres treats NULLs as different, so manual incidents never clash
        Index(
            "uq_incidents_org_external_id",
            "organisation_id",
            "external_incident_id",
            unique=True,
        ),
        # Serves the incident list: newest first, id as the tie-breaker
        Index(
            "ix_incidents_org_created",
            "organisation_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

class Organisation(Base):
    """ORM model for the organisations table.

    One row per customer organisation using IncidentIQ as a service.
    All incidents, reports, and feedback are scoped to an organisation.
    """

    __tablename__ = "organisations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    admin_email: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(
        Integer, nullable=False, default=1
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # One account per tenant, shared by all of its log sources
    gcp_service_account_email: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True
    )
    # Alerts name no repository, so their incidents use this one
    default_github_repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    monthly_analysis_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="200"
    )

class User(Base):
    """A Firebase-authenticated person, optionally linked to an organisation."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    firebase_uid: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey(ORGANISATIONS_ID), nullable=True, index=True
    )
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="member"
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("role IN ('owner', 'member')", name="ck_users_role"),
    )

    @validates("email")
    def _lower_email(self, _key, value: str) -> str:
        return value.strip().lower()    

class APIKey(Base):
    """ORM model for the api_keys table.

    Each organisation can have multiple API keys.
    Keys are hashed before storage — the raw key is shown only once
    at creation time and never stored in plaintext.
    """

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    hash_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")  # 1=legacy SHA-256, 2=HMAC-SHA-256 with pepper
    is_active: Mapped[bool] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

class IngestToken(Base):
    """Secret that lets a monitoring system report alerts for an organisation.

    Stored as an HMAC, like API keys. Rotating a token sets is_active to false
    and fills rotated_at; the old token keeps working for a grace period.
    """

    __tablename__ = "ingest_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey(ORGANISATIONS_ID), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    token_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    rotated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        Index(
            "uq_ingest_tokens_one_active_per_org",
            "organisation_id",
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )

class LogSourceConfig(Base):
    """ORM model for the log_source_configs table.

    Stores how to fetch logs for each organisation. An organisation may have
    several sources; utils.log_sources decides which one an analysis uses.

    auth_mode:
        impersonation: we act as the tenant's service account in
            target_project_id. No customer credential is stored.
        key: the customer's credentials are in Secret Manager under
            secret_name. Deprecated for GCP, use impersonation.
    """

    __tablename__ = "log_source_configs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=False,
        index=True,
    )
    source_type: Mapped[str] = mapped_column(String(30), nullable=False)
    auth_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="key"
    )
    target_project_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    secret_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    config_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    is_active: Mapped[bool] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint(
            "auth_mode IN ('impersonation', 'key')",
            name="ck_log_source_configs_auth_mode",
        ),
    )

class GitHubInstallation(Base):
    """A GitHub account whose repositories an organisation let us read.

    installation_id is GitHub's own id. It is unique, so one installation
    never serves two organisations.
    """

    __tablename__ = "github_installations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey(ORGANISATIONS_ID), nullable=False, index=True
    )
    installation_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, unique=True
    )
    account_login: Mapped[str] = mapped_column(String(255), nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    repository_selection: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    suspended_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

class WebhookConfig(Base):
    """ORM model for the webhook_configs table.

    Stores where to deliver RCA reports for each organisation.
    When the pipeline completes, IncidentIQ POSTs the report
    to the customer's configured webhook URL.
    """

    __tablename__ = "webhook_configs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        unique=True,
        nullable=False,
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    secret: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_delivered_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_delivery_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )

class AgentRun(Base):
    """ORM model for the agent_runs table.

    One row per agent per incident. Tracks what each agent found,
    how long it took, and whether it succeeded or errored.
    """

    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    incident_id: Mapped[str] = mapped_column(
        String(30), ForeignKey(INCIDENTS_ID), nullable=False
    )
    agent_type: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    findings: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=True,
        index=True,
    )
    
class RCAReport(Base):
    """ORM model for the rca_reports table.

    One row per incident (enforced by unique=True on incident_id).
    Stores the final structured RCA report produced by the Report Agent.
    """

    __tablename__ = "rca_reports"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    incident_id: Mapped[str] = mapped_column(
        String(30), ForeignKey(INCIDENTS_ID), unique=True, nullable=False
    )
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    timeline: Mapped[dict] = mapped_column(JSONB, nullable=False)
    hypotheses: Mapped[dict] = mapped_column(JSONB, nullable=False)
    prevention_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_report: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    generated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=True,
        index=True,
    )

class Feedback(Base):
    """ORM model for the feedback table.

    One row per incident (enforced by unique=True on incident_id).
    Stores SRE confirmation or rejection of the RCA hypothesis.
    Used in Phase 2 to calibrate synthesis agent prompts.
    """

    __tablename__ = "feedback"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    incident_id: Mapped[str] = mapped_column(
        String(30), ForeignKey(INCIDENTS_ID), unique=True, nullable=False
    )
    hypothesis_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    verdict: Mapped[str] = mapped_column(String(20), nullable=False)
    actual_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    organisation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=True,
        index=True,
    )

class NotificationConfig(Base):
    """ORM model for the notification_configs table.

    One row per channel per organisation. Supports Slack and PagerDuty.
    Credentials (webhook URL, routing key) are stored in Secret Manager;
    this row holds only the reference name and non-sensitive config.

    A single organisation can have both a Slack and a PagerDuty config
    simultaneously — the unique constraint is on (organisation_id, notification_type).
    """

    __tablename__ = "notification_configs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    organisation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(ORGANISATIONS_ID),
        nullable=False,
        index=True,
    )
    notification_type: Mapped[str] = mapped_column(
        String(20), nullable=False         # "slack" | "pagerduty"
    )
    secret_name: Mapped[str] = mapped_column(
        String(255), nullable=False        # GCP Secret Manager reference
    )
    config_metadata: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True               # e.g. {"channel": "#incidents"}
    )
    is_active: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_notified_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_notification_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "organisation_id",
            "notification_type",
            name="uq_notification_org_type",
        ),
    )    