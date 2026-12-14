"""Add the grade_event outbox used to tell Noteable that feedback was released

Revision ID: 2026121301
Revises: 2026041701
Create Date: 2026-12-13 10:00

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "2026121301"
down_revision = "2026041701"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: older releases created every model table at import time, so
    # the table may already exist when this migration runs.
    if sa.inspect(op.get_bind()).has_table("grade_event"):
        return
    op.create_table(
        "grade_event",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.Unicode(36), nullable=False, unique=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Unicode(255), nullable=True),
    )
    op.create_index("ix_grade_event_next_attempt_at", "grade_event", ["next_attempt_at"])
    op.create_index("ix_grade_event_sent_at", "grade_event", ["sent_at"])


def downgrade():
    if sa.inspect(op.get_bind()).has_table("grade_event"):
        op.drop_table("grade_event")
