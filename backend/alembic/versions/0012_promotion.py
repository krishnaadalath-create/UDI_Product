"""promotion

Revision ID: 0012
Revises: 0011
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('promotion_paths',
    sa.Column('org_id', sa.String(length=36), nullable=False),
    sa.Column('stages', sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql'), nullable=False),
    sa.Column('require_successful_run', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('updated_by', sa.String(length=36), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['org_id'], ['organizations.id'], ),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], ),
    sa.PrimaryKeyConstraint('org_id')
    )
    with op.batch_alter_table('flow_deployments', schema=None) as batch_op:
        batch_op.add_column(sa.Column('via', sa.String(length=16), server_default='deploy', nullable=False))
        batch_op.add_column(sa.Column('from_environment_id', sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column('rollback', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column('note', sa.Text(), server_default='', nullable=False))
        batch_op.add_column(sa.Column('approval_request_id', sa.String(length=36), nullable=True))
        batch_op.create_foreign_key('fk_flow_deployments_from_environment', 'environments', ['from_environment_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('flow_deployments', schema=None) as batch_op:
        batch_op.drop_constraint('fk_flow_deployments_from_environment', type_='foreignkey')
        batch_op.drop_column('approval_request_id')
        batch_op.drop_column('note')
        batch_op.drop_column('rollback')
        batch_op.drop_column('from_environment_id')
        batch_op.drop_column('via')
    op.drop_table('promotion_paths')
