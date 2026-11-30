"""Idempotent native learning-time receipts."""
from alembic import op
import sqlalchemy as sa

revision = "9d1e3f5a7b92"
down_revision = "8c0d2e4f6a91"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("heartbeat_reports",
        sa.Column("student_id", sa.Integer(), sa.ForeignKey("students.id"), primary_key=True),
        sa.Column("report_id", sa.String(36), primary_key=True),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("seconds", sa.Integer(), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_heartbeat_report_created", "heartbeat_reports", ["created_at"])


def downgrade():
    if op.get_bind().execute(sa.text("SELECT COUNT(*) FROM heartbeat_reports")).scalar():
        raise RuntimeError("Heartbeat receipts must be drained before downgrade")
    op.drop_table("heartbeat_reports")
