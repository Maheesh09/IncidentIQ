# pipeline/runner.py
from __future__ import annotations
import uuid
import logging
import asyncio
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import AsyncSessionLocal
from pipeline.graph import build_graph
from pipeline.state import IncidentState
from tools.connectors import LogSourceAccessError, get_connector
from utils.secret_manager import retrieve_secret
from models.incident import AgentRun, Incident, Organisation, RCAReport, WebhookConfig, NotificationConfig
from utils.log_sources import get_active_log_source
from utils.webhook import deliver_webhook
from utils.pagerduty import send_pagerduty_notification
from utils.slack import send_slack_notification

logger = logging.getLogger(__name__)

# Build the graph once at module level — not on every run
pipeline = build_graph()


async def run_pipeline(
    incident_id: str,
    description: str,
    raw_logs: str,
    github_repo_url: str | None,
    reported_at: str,
    organisation_id: str | None = None,
    affected_services: list[str] | None = None,
) -> None:
    """Execute the full LangGraph pipeline for an incident.

    Runs as a FastAPI background task — not in the request/response cycle.
    Fetches logs via connector if organisation has one configured.
    Updates the incident status in the database when complete.

    Args:
        incident_id: The incident ID to analyse.
        description: Plain English incident description.
        raw_logs: Manually uploaded log content (used as fallback).
        github_repo_url: GitHub repository URL. Without one, deploy
            correlation is skipped.
        reported_at: ISO format string of when the incident was reported.
        organisation_id: Organisation UUID string, or None for legacy runs.
        affected_services: Services already known from an alert, if any.

        Requires the incident row to be committed before this runs. Under
        FastAPI BackgroundTasks this is guaranteed — the get_db dependency
        commits before background tasks execute. An out-of-process queue
        (Cloud Tasks) provides no such guarantee; see the transactional
        outbox note below before migrating.
    """
    logger.info(f"Pipeline starting for incident {incident_id}")

    # Fetch logs via connector if available
    try:
        logs_to_analyse = await _fetch_logs_for_incident(
            organisation_id=organisation_id,
            raw_logs=raw_logs,
            reported_at=reported_at,
        )
    except LogSourceAccessError as e:
        logger.warning(f"Incident {incident_id} aborted — {e}")
        await _mark_incident_failed(incident_id, str(e))
        return

    # Refuse to analyse nothing. Without log content the agents still
    # produce a fluent report — inferred entirely from the description —
    # which is indistinguishable from a real analysis. Delivering that to
    # a customer during an outage is worse than delivering an error.
    if not logs_to_analyse or not logs_to_analyse.strip():
        reason = (
            "No logs available for analysis. The configured log source "
            "returned no entries for the investigation window, and no logs "
            "were uploaded manually. Check that the service name and log "
            "filter in your log source configuration match your environment, "
            "and that the incident timestamp is correct."
        )
        logger.error(f"Incident {incident_id} aborted — {reason}")
        await _mark_incident_failed(incident_id, reason)
        return


    async with AsyncSessionLocal() as db:
        try:
            initial_state: IncidentState = {
                "incident_id": incident_id,
                "organisation_id": organisation_id,
                "description": description,
                "raw_logs": logs_to_analyse,
                "github_repo_url": github_repo_url,
                "reported_at": reported_at,
                "severity": None,
                "affected_services": affected_services,
                "investigation_window": None,
                "incident_type": None,
                "log_findings": None,
                "deploy_findings": None,
                "hypotheses": None,
                "final_report": None,
                "errors": [],
            }

            # Record pipeline-level agent runs before invocation
            agent_runs: dict[str, AgentRun] = {}
            for agent_type in PIPELINE_AGENTS:
                agent_runs[agent_type] = await _record_agent_start(
                    db, incident_id, agent_type, organisation_id
                )
            await db.commit()

            # Run the full pipeline
            final_state = await pipeline.ainvoke(initial_state)

            await _record_agent_results(db, agent_runs, final_state)
            final_report = await _persist_results(db, incident_id, final_state)
            await db.commit()

            # Deliver webhook after committing the report
            if final_report:
                await _deliver_webhook_for_org(
                    organisation_id=organisation_id,
                    incident_id=incident_id,
                    final_report=final_report,
                )
                await _deliver_notifications_for_org(
                    organisation_id=organisation_id,
                    incident_id=incident_id,
                    final_report=final_report,
                )

            logging.info(
                f"Pipeline completed successfully for incident {incident_id}"
            )

        except Exception as e:
            logging.exception(f"Pipeline failed for incident {incident_id}: {e}")
            await _mark_failed_in_session(db, incident_id)


PIPELINE_AGENTS = (
    "triage",
    "log_analysis",
    "deploy_correlation",
    "synthesis",
    "report",
)


def _first_error(errors: list[str], agent_type: str) -> str | None:
    """Return the first pipeline error message mentioning the given agent."""
    return next((e for e in errors if agent_type in e), None)


async def _record_agent_results(
    db: AsyncSession,
    agent_runs: dict[str, AgentRun],
    final_state: dict,
) -> None:
    """Mark each agent run completed or failed based on the final pipeline state."""
    errors = final_state.get("errors", [])

    await _record_agent_finish(
        db, agent_runs["triage"],
        status="completed" if _first_error(errors, "triage") is None else "failed",
        findings={
            "severity": final_state.get("severity"),
            "incident_type": final_state.get("incident_type"),
            "affected_services": final_state.get("affected_services"),
            "investigation_window": final_state.get("investigation_window"),
        },
        error_message=_first_error(errors, "triage"),
    )

    # Remaining agents succeed when they produced output.
    outputs = {
        "log_analysis": final_state.get("log_findings"),
        "deploy_correlation": final_state.get("deploy_findings"),
        "synthesis": final_state.get("hypotheses"),
        "report": final_state.get("final_report"),
    }
    for agent_type, output in outputs.items():
        findings = {"hypotheses": output} if agent_type == "synthesis" else output
        await _record_agent_finish(
            db, agent_runs[agent_type],
            status="completed" if output else "failed",
            findings=findings,
            error_message=_first_error(errors, agent_type),
        )


async def _persist_results(
    db: AsyncSession,
    incident_id: str,
    final_state: dict,
) -> dict | None:
    """Store the RCA report and mark the incident completed. Does not commit.

    Returns:
        The final report dict, or None if the pipeline produced none.
    """
    result = await db.execute(
        select(Incident).where(Incident.id == incident_id)
    )
    incident = result.scalar_one_or_none()

    final_report = final_state.get("final_report")
    if final_report:
        db.add(RCAReport(
            incident_id=incident_id,
            organisation_id=incident.organisation_id if incident else None,
            summary=final_report.get("summary", ""),
            timeline=final_report.get("timeline", []),
            hypotheses=final_report.get("root_causes", []),
            prevention_note=final_report.get("prevention_note"),
            raw_report=final_report,
            generated_at=datetime.now(timezone.utc).isoformat(),
        ))

    if incident:
        incident.status = "completed"
        incident.severity = final_state.get("severity")
        incident.incident_type = final_state.get("incident_type")
        incident.affected_services = final_state.get("affected_services")
        incident.investigation_window = final_state.get("investigation_window")
        incident.completed_at = datetime.now(timezone.utc).isoformat()
        incident.analysis_duration_seconds = (
            final_report.get("analysis_duration_seconds")
            if final_report
            else None
        )
    return final_report


async def _mark_failed_in_session(db: AsyncSession, incident_id: str) -> None:
    """Best-effort: mark the incident failed using the pipeline's own session."""
    try:
        result = await db.execute(
            select(Incident).where(Incident.id == incident_id)
        )
        incident = result.scalar_one_or_none()
        if incident:
            incident.status = "failed"
            incident.completed_at = datetime.now(timezone.utc).isoformat()
        await db.commit()
    except Exception as db_error:
        logging.exception(
            f"Failed to mark incident {incident_id} as failed: {db_error}"
        )


async def _record_agent_start(
    db: AsyncSession,
    incident_id: str,
    agent_type: str,
    organisation_id: str | None,
) -> AgentRun:
    """Create an AgentRun record when an agent begins execution.

    Args:
        db: Active database session.
        incident_id: The incident being analysed.
        agent_type: Name of the agent starting (e.g. 'triage').
        organisation_id: Organisation that owns the incident, if any.

    Returns:
        The created AgentRun ORM object.
    """
    agent_run = AgentRun(
        incident_id=incident_id,
        organisation_id=uuid.UUID(organisation_id) if organisation_id else None,
        agent_type=agent_type,
        status="running",
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    db.add(agent_run)
    await db.flush()
    return agent_run


async def _record_agent_finish(
    db: AsyncSession,
    agent_run: AgentRun,
    status: str,
    findings: dict | None = None,
    error_message: str | None = None,
) -> None:
    """Update an AgentRun record when an agent completes or fails.

    Args:
        db: Active database session.
        agent_run: The AgentRun object to update.
        status: Final status — 'completed' or 'failed'.
        findings: Structured output from the agent, if any.
        error_message: Error description if the agent failed.
    """
    completed_at = datetime.now(timezone.utc).isoformat()

    started = datetime.fromisoformat(agent_run.started_at)
    completed = datetime.fromisoformat(completed_at)
    duration_ms = int((completed - started).total_seconds() * 1000)

    agent_run.status = status
    agent_run.findings = findings
    agent_run.error_message = error_message
    agent_run.completed_at = completed_at
    agent_run.duration_ms = duration_ms

    await db.flush()                

async def _fetch_logs_for_incident(
    organisation_id: str | None,
    raw_logs: str,
    reported_at: str,
) -> str:
    """Fetch logs using the organisation's configured log source connector.

    If the organisation has a log source configured, fetches logs
    automatically. Falls back to manual upload logs if not configured
    or if fetching fails.

    Args:
        organisation_id: The organisation's UUID string, or None.
        raw_logs: Manually uploaded log content as fallback.
        reported_at: ISO format incident reported time for window calc.

    Returns:
        Log content as a plain string ready for the pipeline.

    Raises:
        LogSourceAccessError: If the customer has to fix their log source and
            no logs were uploaded to use instead.
    """
    if not organisation_id:
        logging.info("No organisation_id — using manual logs")
        return raw_logs

    async with AsyncSessionLocal() as db:
        log_source = await get_active_log_source(db, uuid.UUID(organisation_id))
        organisation = await db.get(Organisation, uuid.UUID(organisation_id))

    if not log_source or log_source.source_type == "manual":
        logging.info(
            f"Org {organisation_id} using manual log upload"
        )
        return raw_logs

    # Impersonation needs no stored credentials
    try:
        credentials = (
            None
            if log_source.auth_mode == "impersonation"
            else await retrieve_secret(log_source.secret_name)
        )
    except RuntimeError as e:
        logging.exception(
            f"Failed to retrieve credentials for org {organisation_id}: {e}"
            f" — falling back to manual logs"
        )
        return raw_logs

    # Calculate a basic window for log fetching
    try:
        from datetime import timedelta
        reported = datetime.fromisoformat(
            reported_at.replace("Z", "+00:00")
        )
        window_start = (reported - timedelta(minutes=30)).isoformat()
        window_end = reported.isoformat()
    except ValueError:
        window_start = reported_at
        window_end = reported_at

    # Build the connector and fetch logs
    try:
        connector = await get_connector(
            source_type=log_source.source_type,
            credentials=credentials,
            config_metadata=log_source.config_metadata,
            auth_mode=log_source.auth_mode,
            service_account_email=organisation.gcp_service_account_email,
            target_project_id=log_source.target_project_id,
        )

        # Only the GCP connector can search without a service name
        service_name = (log_source.config_metadata or {}).get(
            "service_name", None if log_source.source_type == "gcp" else "unknown"
        )

        fetched_logs = await connector.fetch_logs(
            service_name=service_name,
            window_start=window_start,
            window_end=window_end,
        )

        if fetched_logs:
            logging.info(
                f"Fetched {len(fetched_logs)} chars of logs "
                f"via {log_source.source_type} connector "
                f"for org {organisation_id}"
            )
            return fetched_logs

        logging.warning(
            f"Connector returned empty logs for org {organisation_id} "
            f"— falling back to manual logs"
        )
        return raw_logs

    except LogSourceAccessError:
        if raw_logs:
            return raw_logs
        raise

    except Exception as e:
        logging.exception(
            f"Connector failed for org {organisation_id}: {e} "
            f"— falling back to manual logs"
        )
        return raw_logs
    
async def _deliver_webhook_for_org(
    organisation_id: str | None,
    incident_id: str,
    final_report: dict,
) -> None:
    """Deliver RCA report webhook for the organisation if configured.

    Fetches the organisation's webhook config and delivers the report.
    Updates last_delivered_at and last_delivery_status in the database.

    Args:
        organisation_id: The organisation's UUID string, or None.
        incident_id: The incident ID for the report.
        final_report: The complete RCA report dict.
    """
    if not organisation_id:
        return

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(WebhookConfig).where(
                WebhookConfig.organisation_id == uuid.UUID(organisation_id),
                WebhookConfig.is_active == 1,
            )
        )
        webhook_config = result.scalar_one_or_none()

        if not webhook_config:
            logging.info(
                f"No webhook configured for org {organisation_id}"
            )
            return

        logging.info(
            f"Delivering webhook for incident {incident_id} "
            f"to {webhook_config.url}"
        )

        success = await deliver_webhook(
            url=webhook_config.url,
            secret=webhook_config.secret,
            incident_id=incident_id,
            report=final_report,
        )

        # Update delivery status in database
        webhook_config.last_delivered_at = (
            datetime.now(timezone.utc).isoformat()
        )
        webhook_config.last_delivery_status = (
            "success" if success else "failed"
        )
        await db.commit()

        if success:
            logging.info(
                f"Webhook delivered for incident {incident_id}"
            )
        else:
            logging.exception(
                f"Webhook delivery failed for incident {incident_id}"
            )    

async def _mark_incident_failed(incident_id: str, reason: str) -> None:
    """Mark an incident as failed with a customer-visible reason.

    Used when the pipeline cannot run at all — for example when no logs
    could be obtained. Writes the reason to the incident so the customer
    sees it via GET /incidents/{id} rather than only in server logs.

    Args:
        incident_id: The incident to mark failed.
        reason: Plain English explanation shown to the customer.
    """
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Incident).where(Incident.id == incident_id)
            )
            incident = result.scalar_one_or_none()
            if incident:
                incident.status = "failed"
                incident.error_message = reason
                incident.completed_at = datetime.now(timezone.utc).isoformat()
                await db.commit()
    except Exception as e:
        logging.exception(
            f"Could not mark incident {incident_id} as failed: {e}"
        )            

async def _deliver_notifications_for_org(
    organisation_id: str | None,
    incident_id: str,
    final_report: dict,
) -> None:
    """Deliver Slack and PagerDuty notifications for the organisation.

    Queries all active notification configs, fires deliveries concurrently,
    then stamps each row with last_notified_at and last_notification_status.
    Never raises — notification failure must not affect the incident record.

    Args:
        organisation_id: The organisation's UUID string, or None.
        incident_id: The incident ID for the notification header.
        final_report: The complete RCA report dict from the Report Agent.
    """
    if not organisation_id:
        return

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(NotificationConfig).where(
                    NotificationConfig.organisation_id == uuid.UUID(organisation_id),
                    NotificationConfig.is_active == 1,
                )
            )
            configs = {n.notification_type: n for n in result.scalars()}

            if not configs:
                logging.info(
                    f"No notification channels configured for org {organisation_id}"
                )
                return

            # Build coroutines for each configured channel
            tasks: list[tuple[str, object]] = []

            if "slack" in configs:
                slack = configs["slack"]
                tasks.append((
                    "slack",
                    send_slack_notification(
                        secret_name=slack.secret_name,
                        incident_id=incident_id,
                        report=final_report,
                        config_metadata=slack.config_metadata,
                    ),
                ))

            if "pagerduty" in configs:
                pd = configs["pagerduty"]
                tasks.append((
                    "pagerduty",
                    send_pagerduty_notification(
                        secret_name=pd.secret_name,
                        incident_id=incident_id,
                        report=final_report,
                        config_metadata=pd.config_metadata,
                    ),
                ))

            if not tasks:
                return

            # Fire both concurrently — they're independent external calls.
            # return_exceptions=True means a Slack failure doesn't cancel PagerDuty.
            channel_names = [name for name, _ in tasks]
            coros = [coro for _, coro in tasks]
            results = await asyncio.gather(*coros, return_exceptions=True)

            # Stamp each config row with delivery outcome
            now = datetime.now(timezone.utc).isoformat()
            for channel, outcome in zip(channel_names, results, strict=True):
                config = configs[channel]
                config.last_notified_at = now

                if isinstance(outcome, Exception):
                    logging.exception(
                        f"{channel} notification raised for incident "
                        f"{incident_id}: {outcome}"
                    )
                    config.last_notification_status = "failed"
                elif outcome is True:
                    config.last_notification_status = "success"
                    logging.info(
                        f"{channel} notification delivered for {incident_id}"
                    )
                else:
                    config.last_notification_status = "failed"

            await db.commit()
    except Exception as e:
        logging.exception(
            f"Notification delivery failed for org {organisation_id}, "
            f"incident {incident_id}: {e}"
        )        