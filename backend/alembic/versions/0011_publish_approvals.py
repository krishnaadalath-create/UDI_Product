"""publish_approvals

Revision ID: 0011
Revises: 0010
"""
from alembic import op
import sqlalchemy as sa

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('publish_approval_policies',
    sa.Column('org_id', sa.String(length=36), nullable=False),
    sa.Column('required_approvals', sa.Integer(), nullable=False),
    sa.Column('ttl_hours', sa.Integer(), nullable=False),
    sa.Column('updated_by', sa.String(length=36), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['org_id'], ['organizations.id'], ),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], ),
    sa.PrimaryKeyConstraint('org_id')
    )
    with op.batch_alter_table('approval_requests', schema=None) as batch_op:
        batch_op.alter_column('environment_id', existing_type=sa.String(length=36), nullable=True)


def downgrade() -> None:
    # publish requests have no environment: they cannot be represented before this revision
    op.execute("DELETE FROM approval_decisions WHERE request_id IN (SELECT id FROM approval_requests WHERE environment_id IS NULL)")
    op.execute("DELETE FROM approval_requests WHERE environment_id IS NULL")
    with op.batch_alter_table('approval_requests', schema=None) as batch_op:
        batch_op.alter_column('environment_id', existing_type=sa.String(length=36), nullable=False)
    op.drop_table('publish_approval_policies')
