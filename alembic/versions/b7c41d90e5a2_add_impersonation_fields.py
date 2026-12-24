"""add impersonation fields to log source config

Revision ID: b7c41d90e5a2
Revises: d6df79bd59df
Create Date: 2026-12-23

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa

revision: str = 'b7c41d90e5a2'
down_revision: str | None = 'd6df79bd59df'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = 'log_source_configs'
ORGANISATION_UNIQUE = 'log_source_configs_organisation_id_key'
SERVICE_ACCOUNT_UNIQUE = 'organisations_gcp_service_account_email_key'


def upgrade() -> None:
    op.add_column(
        'organisations',
        sa.Column('gcp_service_account_email', sa.String(255), nullable=True),
    )
    op.create_unique_constraint(
        SERVICE_ACCOUNT_UNIQUE, 'organisations', ['gcp_service_account_email']
    )

    # The server default turns every existing row into 'key'
    op.add_column(
        TABLE,
        sa.Column('auth_mode', sa.String(20), nullable=False, server_default='key'),
    )
    op.create_check_constraint(
        'ck_log_source_configs_auth_mode',
        TABLE,
        "auth_mode IN ('impersonation', 'key')",
    )
    op.add_column(TABLE, sa.Column('target_project_id', sa.String(100), nullable=True))
    op.alter_column(TABLE, 'secret_name', existing_type=sa.String(255), nullable=True)

    op.drop_constraint(ORGANISATION_UNIQUE, TABLE, type_='unique')
    op.create_index('ix_log_source_configs_organisation_id', TABLE, ['organisation_id'])


def downgrade() -> None:
    # The old schema holds one source per organisation and needs a secret, so
    # sources it cannot represent are removed. The newest key source is kept.
    op.execute("DELETE FROM log_source_configs WHERE secret_name IS NULL")
    op.execute(
        """
        DELETE FROM log_source_configs
        WHERE id NOT IN (
            SELECT DISTINCT ON (organisation_id) id
            FROM log_source_configs
            ORDER BY organisation_id, is_active DESC,
                     COALESCE(updated_at, created_at) DESC
        )
        """
    )

    op.drop_index('ix_log_source_configs_organisation_id', table_name=TABLE)
    op.create_unique_constraint(ORGANISATION_UNIQUE, TABLE, ['organisation_id'])

    op.alter_column(TABLE, 'secret_name', existing_type=sa.String(255), nullable=False)
    op.drop_column(TABLE, 'target_project_id')
    op.drop_constraint('ck_log_source_configs_auth_mode', TABLE, type_='check')
    op.drop_column(TABLE, 'auth_mode')

    op.drop_constraint(SERVICE_ACCOUNT_UNIQUE, 'organisations', type_='unique')
    op.drop_column('organisations', 'gcp_service_account_email')
