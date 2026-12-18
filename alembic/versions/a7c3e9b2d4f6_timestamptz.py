"""every datetime column is timestamptz

Revision ID: a7c3e9b2d4f6
Revises: f2a8c4e6b1d3
Create Date: 2026-12-15 10:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7c3e9b2d4f6"
down_revision: str | Sequence[str] | None = "f2a8c4e6b1d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("accounts", "created_at"),
    ("accounts", "updated_at"),
    ("categories", "archived_at"),
    ("household_members", "created_at"),
    ("idempotency_keys", "created_at"),
    ("cards", "created_at"),
    ("import_batches", "uploaded_at"),
    ("import_batches", "voided_at"),
    ("import_jobs", "run_after"),
    ("import_jobs", "claimed_at"),
    ("import_jobs", "created_at"),
    ("import_jobs", "finished_at"),
    ("statements", "created_at"),
    ("transactions", "created_at"),
    ("transactions", "updated_at"),
    ("category_rules", "created_at"),
)


def _retype(target: str) -> None:
    """Retype every column, reading the stored values in the session's own time zone.

    Every writer is database-side (`now()`, `clock_timestamp()`), so a stored naive value is
    in the zone the writing server ran in; this migration's connection is not pinned, so
    `current_setting('TimeZone')` is that same zone. The upgrade and the downgrade use the
    same expression, so they are symmetric."""
    for table, column in COLUMNS:
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {target} "
            f"USING {column} AT TIME ZONE current_setting('TimeZone')"
        )


def upgrade() -> None:
    """`timestamp` to `timestamptz` for all 16 datetime columns."""
    _retype("timestamptz")


def downgrade() -> None:
    """`timestamptz` back to `timestamp`, in the session's time zone."""
    _retype("timestamp")
