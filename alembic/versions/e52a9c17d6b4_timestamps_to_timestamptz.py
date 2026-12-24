"""store all timestamps as timestamptz

Old rows hold ISO 8601 text. If one of them is not a date, Postgres stops with
an error and nothing changes. docs/timestamp-migration.md explains how to find
such rows first.

Revision ID: e52a9c17d6b4
Revises: d41b7e60c8f3
Create Date: 2026-12-23

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = 'e52a9c17d6b4'
down_revision: str | None = 'd41b7e60c8f3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW_BY_DEFAULT = {
    'api_keys': ['created_at'],
    'feedback': ['submitted_at'],
    'incidents': ['created_at'],
    'log_source_configs': ['created_at'],
    'notification_configs': ['created_at'],
    'organisations': ['created_at'],
    'rca_reports': ['generated_at'],
    'webhook_configs': ['created_at'],
}
NO_DEFAULT = {
    'agent_runs': ['started_at', 'completed_at'],
    'api_keys': ['last_used_at'],
    'incidents': ['reported_at', 'started_at', 'completed_at'],
    'log_source_configs': ['updated_at'],
    'notification_configs': ['updated_at', 'last_notified_at'],
    'webhook_configs': ['updated_at', 'last_delivered_at'],
}
TABLES = sorted(NOW_BY_DEFAULT.keys() | NO_DEFAULT.keys())

ISO_8601 = 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'


def _convert(new_type: sa.types.TypeEngine, expression: str) -> None:
    """Change the type of every column, with one table rewrite per table."""
    # Text without an offset is UTC, and to_char must write UTC
    op.execute("SET LOCAL TIME ZONE 'UTC'")
    sql_type = new_type.compile(op.get_bind().dialect)

    for table in TABLES:
        with_default = NOW_BY_DEFAULT.get(table, [])
        columns = with_default + NO_DEFAULT.get(table, [])
        changes = [f'ALTER COLUMN {column} DROP DEFAULT' for column in with_default]
        changes += [
            f'ALTER COLUMN {column} TYPE {sql_type} USING {expression.format(column=column)}'
            for column in columns
        ]
        changes += [f'ALTER COLUMN {column} SET DEFAULT now()' for column in with_default]
        op.execute(f'ALTER TABLE {table} ' + ', '.join(changes))


def upgrade() -> None:
    _convert(sa.DateTime(timezone=True), '{column}::timestamptz')
    op.create_index(
        'ix_incidents_org_created',
        'incidents',
        ['organisation_id', sa.text('created_at DESC'), sa.text('id DESC')],
    )


def downgrade() -> None:
    op.drop_index('ix_incidents_org_created', table_name='incidents')
    _convert(sa.String(50), f"to_char({{column}}, '{ISO_8601}')")
