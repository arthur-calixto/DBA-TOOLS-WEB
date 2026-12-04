"""Additive launcher pairing and single-use grants; no credential duplication."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = '0004_launcher'
down_revision = '0003_connections'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('launcher_devices',
        sa.Column('id', sa.Uuid(as_uuid=False), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('name', sa.String(160), nullable=False),
        sa.Column('public_key', sa.String(200), nullable=False, unique=True),
        sa.Column('auth_version', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.BigInteger(), nullable=False),
        sa.Column('revoked_at', sa.BigInteger()))
    op.create_index('ix_launcher_devices_user_id', 'launcher_devices', ['user_id'])
    op.create_table('launcher_tickets',
        sa.Column('token_hash', sa.String(64), primary_key=True),
        sa.Column('device_id', sa.Uuid(as_uuid=False), sa.ForeignKey('launcher_devices.id'), nullable=False),
        sa.Column('session_hash', sa.String(64), sa.ForeignKey('auth_sessions.id_hash'), nullable=False),
        sa.Column('connection_id', sa.Uuid(as_uuid=False), sa.ForeignKey('connections.id'), nullable=False),
        sa.Column('snapshot', sa.JSON().with_variant(JSONB(), 'postgresql'), nullable=False),
        sa.Column('expires_at', sa.BigInteger(), nullable=False),
        sa.Column('used_at', sa.BigInteger()))
    op.create_index('ix_launcher_tickets_device_id', 'launcher_tickets', ['device_id'])
    op.create_index('ix_launcher_tickets_expires_at', 'launcher_tickets', ['expires_at'])


def downgrade():
    op.drop_table('launcher_tickets')
    op.drop_table('launcher_devices')
