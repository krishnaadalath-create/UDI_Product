"""sso

Revision ID: 0016
Revises: 0015
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None
J = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), 'postgresql')


def upgrade() -> None:
    op.create_table('sso_providers',
    sa.Column('id', sa.String(length=36), nullable=False), sa.Column('org_id', sa.String(length=36), nullable=False), sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False), sa.Column('enabled', sa.Boolean(), nullable=False), sa.Column('issuer', sa.String(length=500), nullable=False),
    sa.Column('client_id', sa.String(length=300), nullable=False), sa.Column('client_secret_ref', sa.String(length=300), nullable=True), sa.Column('scopes', sa.String(length=200), nullable=False),
    sa.Column('discovery', J, nullable=False), sa.Column('idp_entity_id', sa.String(length=500), nullable=False), sa.Column('idp_sso_url', sa.String(length=500), nullable=False),
    sa.Column('idp_certificates', J, nullable=False), sa.Column('sp_entity_id', sa.String(length=500), nullable=False), sa.Column('allowed_domains', J, nullable=False),
    sa.Column('jit_provisioning', sa.Boolean(), nullable=False), sa.Column('default_role', sa.String(length=64), nullable=False), sa.Column('group_claim', sa.String(length=100), nullable=False),
    sa.Column('group_role_map', J, nullable=False), sa.Column('email_claim', sa.String(length=100), nullable=False), sa.Column('require_verified_email', sa.Boolean(), nullable=False),
    sa.Column('enforce', sa.Boolean(), nullable=False), sa.Column('created_by', sa.String(length=36), nullable=False), sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ), sa.ForeignKeyConstraint(['org_id'], ['organizations.id'], ), sa.PrimaryKeyConstraint('id'), sa.UniqueConstraint('org_id', 'name'))
    op.create_table('user_identities',
    sa.Column('id', sa.String(length=36), nullable=False), sa.Column('user_id', sa.String(length=36), nullable=False), sa.Column('provider_id', sa.String(length=36), nullable=False),
    sa.Column('subject', sa.String(length=300), nullable=False), sa.Column('email_at_link', sa.String(length=320), nullable=False), sa.Column('linked_at', sa.DateTime(), nullable=False),
    sa.Column('last_login_at', sa.DateTime(), nullable=True), sa.ForeignKeyConstraint(['provider_id'], ['sso_providers.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ), sa.PrimaryKeyConstraint('id'), sa.UniqueConstraint('provider_id', 'subject'))
    op.create_table('sso_transactions',
    sa.Column('id', sa.String(length=64), nullable=False), sa.Column('provider_id', sa.String(length=36), nullable=False), sa.Column('binding_hash', sa.String(length=64), nullable=False),
    sa.Column('nonce', sa.String(length=64), nullable=False), sa.Column('code_verifier', sa.String(length=128), nullable=False), sa.Column('request_id', sa.String(length=80), nullable=False),
    sa.Column('return_to', sa.String(length=300), nullable=False), sa.Column('created_at', sa.DateTime(), nullable=False), sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True), sa.ForeignKeyConstraint(['provider_id'], ['sso_providers.id'], ondelete='CASCADE'), sa.PrimaryKeyConstraint('id'))
    op.create_table('sso_exchanges',
    sa.Column('id', sa.String(length=64), nullable=False), sa.Column('user_id', sa.String(length=36), nullable=False), sa.Column('method', sa.String(length=16), nullable=False),
    sa.Column('return_to', sa.String(length=300), nullable=False), sa.Column('created_at', sa.DateTime(), nullable=False), sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('used_at', sa.DateTime(), nullable=True), sa.ForeignKeyConstraint(['user_id'], ['users.id'], ), sa.PrimaryKeyConstraint('id'))
    op.create_table('sso_assertions',
    sa.Column('id', sa.String(length=200), nullable=False), sa.Column('provider_id', sa.String(length=36), nullable=False), sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'))


def downgrade() -> None:
    for t in ('sso_assertions', 'sso_exchanges', 'sso_transactions', 'user_identities', 'sso_providers'):
        op.drop_table(t)
