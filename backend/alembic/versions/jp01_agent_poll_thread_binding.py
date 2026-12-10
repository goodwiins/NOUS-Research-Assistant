"""Preserve agent poll authorization binding when a thread is purged.

Revision ID: jp01_agent_poll_thread_binding
Revises: fk01_purge_path_fk_indexes
"""

import alembic.op as op
import sqlalchemy as sa

revision = "jp01_agent_poll_thread_binding"
down_revision = "fk01_purge_path_fk_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("agent_runs", sa.Column("poll_thread_id", sa.Uuid(), nullable=True))
    op.add_column(
        "agent_runs",
        sa.Column(
            "poll_binding_known",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    # Existing bound runs have a verifiable identity. Existing NULL rows may
    # be threadless or already purged, so they remain unknown and unreadable
    # through the durable fallback.
    op.execute(
        "UPDATE agent_runs SET poll_thread_id = thread_id, "
        "poll_binding_known = true WHERE thread_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("agent_runs", "poll_binding_known")
    op.drop_column("agent_runs", "poll_thread_id")
