"""Minute-bucketed HTTP metrics for ops monitoring."""
from alembic import op
import sqlalchemy as sa

revision = "e2f4a6b8c0d1"
down_revision = "9d1e3f5a7b92"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ops_http_minutes",
        sa.Column("minute_ts", sa.Integer(), primary_key=True),
        sa.Column("method", sa.String(10), primary_key=True),
        sa.Column("route", sa.String(120), primary_key=True),
        sa.Column("status_class", sa.String(8), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("latency_sum_ms", sa.Float(), nullable=False, server_default="0"),
        sa.Column("latency_max_ms", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("ix_ops_http_minutes_ts", "ops_http_minutes", ["minute_ts"])


def downgrade():
    op.drop_index("ix_ops_http_minutes_ts", table_name="ops_http_minutes")
    op.drop_table("ops_http_minutes")
