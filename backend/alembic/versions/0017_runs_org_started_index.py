"""composite index for the newest-runs query

Revision ID: 0017
Revises: 0016
"""
from alembic import op

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index('ix_execution_runs_org_started', 'execution_runs', ['org_id', 'started_at'])


def downgrade() -> None:
    op.drop_index('ix_execution_runs_org_started', table_name='execution_runs')
