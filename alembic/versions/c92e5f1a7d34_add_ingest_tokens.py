"""add ingest tokens and external incident ids

Revision ID: c92e5f1a7d34
Revises: b7c41d90e5a2
Create Date: 2026-12-23

"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'c92e5f1a7d34'
down_revision: str | None = 'b7c41d90e5a2'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'ingest_tokens',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('organisation_id', sa.UUID(), nullable=False),
        sa.Column('token_hash', sa.String(64), nullable=False),
        sa.Column('token_prefix', sa.String(12), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('rotated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['organisation_id'], ['organisations.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('token_hash'),
    )
    op.create_index('ix_ingest_tokens_organisation_id', 'ingest_tokens', ['organisation_id'])
    op.create_index(
        'uq_ingest_tokens_one_active_per_org',
        'ingest_tokens',
        ['organisation_id'],
        unique=True,
        postgresql_where=sa.text('is_active'),
    )

    op.add_column(
        'incidents',
        sa.Column('triggered_by', sa.String(10), server_default='manual', nullable=False),
    )
    op.create_check_constraint(
        'ck_incidents_triggered_by', 'incidents', "triggered_by IN ('manual', 'alert')"
    )
    op.add_column('incidents', sa.Column('external_incident_id', sa.String(255), nullable=True))
    op.add_column('incidents', sa.Column('alert_payload', postgresql.JSONB(), nullable=True))
    op.create_index(
        'uq_incidents_org_external_id',
        'incidents',
        ['organisation_id', 'external_incident_id'],
        unique=True,
    )
    op.alter_column('incidents', 'github_repo_url', existing_type=sa.Text(), nullable=True)

    op.add_column('organisations', sa.Column('default_github_repo_url', sa.Text(), nullable=True))
    op.add_column(
        'organisations',
        sa.Column('monthly_analysis_limit', sa.Integer(), server_default='200', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('organisations', 'monthly_analysis_limit')
    op.drop_column('organisations', 'default_github_repo_url')

    # The old schema requires a value here
    op.execute("UPDATE incidents SET github_repo_url = '' WHERE github_repo_url IS NULL")
    op.alter_column('incidents', 'github_repo_url', existing_type=sa.Text(), nullable=False)
    op.drop_index('uq_incidents_org_external_id', table_name='incidents')
    op.drop_column('incidents', 'alert_payload')
    op.drop_column('incidents', 'external_incident_id')
    op.drop_constraint('ck_incidents_triggered_by', 'incidents', type_='check')
    op.drop_column('incidents', 'triggered_by')

    op.drop_table('ingest_tokens')
