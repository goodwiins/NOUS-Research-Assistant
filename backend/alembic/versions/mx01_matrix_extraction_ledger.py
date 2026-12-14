"""Reserve matrix extraction spend and recover dispatch after a crash.

Expand-only. The run row is both the rolling budget charge and the durable
dispatch intent. An active pair index prevents a second accepted task for the
same pinned matrix/document input while the first has not terminated.

Revision ID: mx01_matrix_extraction_ledger
Revises: jp01_agent_poll_thread_binding
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "mx01_matrix_extraction_ledger"
down_revision = "jp01_agent_poll_thread_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "matrix_extraction_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("task_id", sa.String(64), nullable=False),
        sa.Column("matrix_id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("form_version_id", sa.Uuid(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("cost_units", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column(
            "dispatch_attempts", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("run_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dispatch_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("cost_units > 0", name="ck_matrix_extraction_run_cost"),
        sa.CheckConstraint(
            "run_attempts >= 0", name="ck_matrix_extraction_run_attempts"
        ),
        sa.CheckConstraint(
            "status IN ('pending','dispatching','queued','running',"
            "'completed','failed','cancelled')",
            name="ck_matrix_extraction_run_status",
        ),
    )
    op.create_index(
        "uq_matrix_extraction_run_task",
        "matrix_extraction_runs",
        ["task_id"],
        unique=True,
    )
    op.create_index(
        "idx_matrix_extraction_run_org_window",
        "matrix_extraction_runs",
        ["organization_id", "created_at"],
    )
    op.create_index(
        "idx_matrix_extraction_run_user_window",
        "matrix_extraction_runs",
        ["user_id", "created_at"],
    )
    op.create_index(
        "idx_matrix_extraction_run_relay",
        "matrix_extraction_runs",
        ["status", "dispatch_after"],
    )

    op.create_table(
        "matrix_extraction_pairs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("matrix_extraction_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("matrix_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("form_version_id", sa.Uuid(), nullable=False),
        sa.Column("source_hash", sa.String(64), nullable=False),
        sa.Column("text_sha256", sa.String(64), nullable=False),
        sa.Column("result", sa.String(16), nullable=True),
        sa.Column("terminal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "result IS NULL OR result IN ('completed','failed','skipped','cancelled')",
            name="ck_matrix_extraction_pair_result",
        ),
    )
    op.create_index(
        "idx_matrix_extraction_pair_run", "matrix_extraction_pairs", ["run_id"]
    )
    op.create_index(
        "uq_matrix_extraction_active_pair",
        "matrix_extraction_pairs",
        [
            "matrix_id",
            "document_id",
            "form_version_id",
            "source_hash",
            "text_sha256",
        ],
        unique=True,
        postgresql_where=sa.text("terminal_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("matrix_extraction_pairs")
    op.drop_table("matrix_extraction_runs")
