"""reservation integrity (unique open requests/reservations) and subscription requests

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-12

Data repair first (so the unique indexes can be created on databases that already contain duplicate or orphaned
rows from the old behaviour), then the constraints, then the new table. No credentials/accounts are touched.
"""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

OPEN = "('WAITING_FOR_SERVER','SLOT_RESERVED')"


def upgrade() -> None:
    bind = op.get_bind()
    # 1. keep only the newest open request per user+platform+broker
    bind.exec_driver_sql(f"""
        UPDATE pending_connections SET status = 'CANCELLED', terminal_id = NULL
        WHERE status IN {OPEN} AND id IN (
            SELECT id FROM (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id, platform, broker_id ORDER BY created_at DESC, id) AS rn
                FROM pending_connections WHERE status IN {OPEN}) WHERE rn > 1)""")
    # 2. SLOT_RESERVED requests without a live reserved terminal go back to the queue
    bind.exec_driver_sql("""
        UPDATE pending_connections SET status = 'WAITING_FOR_SERVER', terminal_id = NULL
        WHERE status = 'SLOT_RESERVED' AND (terminal_id IS NULL OR terminal_id NOT IN
              (SELECT id FROM terminal_instances WHERE status = 'RESERVED'))""")
    # 3. reserved terminals that no open request owns are orphans: free their capacity
    bind.exec_driver_sql("""
        UPDATE terminal_instances
        SET status = 'RELEASED', desired_state = 'STOPPED', released_at = CURRENT_TIMESTAMP,
            last_error = 'migration 0002: orphan reservation'
        WHERE status = 'RESERVED' AND NOT EXISTS (
            SELECT 1 FROM pending_connections p
            WHERE p.id = terminal_instances.pending_id AND p.status = 'SLOT_RESERVED' AND p.terminal_id = terminal_instances.id)""")

    op.create_index("uq_pending_open", "pending_connections", ["user_id", "platform", "broker_id"], unique=True,
                    sqlite_where=sa.text("status IN ('WAITING_FOR_SERVER','SLOT_RESERVED')"))
    op.create_index("uq_terminal_reserved_pending", "terminal_instances", ["pending_id"], unique=True,
                    sqlite_where=sa.text("status = 'RESERVED'"))

    op.create_table(
        "subscription_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("plan_days", sa.Integer(), nullable=False),
        sa.Column("plan_label", sa.String(32), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decided_by", sa.BigInteger(), nullable=True),
    )
    op.create_index("ix_subscription_requests_user_id", "subscription_requests", ["user_id"])
    op.create_index("ix_subscription_requests_status", "subscription_requests", ["status"])
    op.create_index("uq_subreq_open", "subscription_requests", ["user_id"], unique=True, sqlite_where=sa.text("status = 'PENDING'"))


def downgrade() -> None:
    op.drop_index("uq_subreq_open", table_name="subscription_requests")
    op.drop_index("ix_subscription_requests_status", table_name="subscription_requests")
    op.drop_index("ix_subscription_requests_user_id", table_name="subscription_requests")
    op.drop_table("subscription_requests")
    op.drop_index("uq_terminal_reserved_pending", table_name="terminal_instances")
    op.drop_index("uq_pending_open", table_name="pending_connections")
