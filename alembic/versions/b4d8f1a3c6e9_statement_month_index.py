"""statement month index: the volgnummer restarts every January

A statement is placed by its year and volgnummer, as a generated `month_index`, and the
unique constraint moves from `(account_id, volgnummer)` to `(account_id, month_index)`.

The downgrade fails if two statements of an account share a volgnummer in different years.

Revision ID: b4d8f1a3c6e9
Revises: a7c3e9b2d4f6
Create Date: 2026-12-16 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4d8f1a3c6e9"
down_revision: str | Sequence[str] | None = "a7c3e9b2d4f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A frozen copy: a migration must not follow the application's constants.
MONTH_INDEX_SQL = "CAST(EXTRACT(YEAR FROM statement_date) AS integer) * 12 + volgnummer - 1"


def upgrade() -> None:
    """Add the generated month index and make it the statement's identity per account."""
    op.add_column(
        "statements",
        sa.Column(
            "month_index",
            sa.Integer(),
            sa.Computed(MONTH_INDEX_SQL, persisted=True),
            nullable=False,
        ),
    )
    op.drop_constraint(op.f("uq_statements_account_id"), "statements", type_="unique")
    op.create_unique_constraint(
        op.f("uq_statements_account_id"), "statements", ["account_id", "month_index"]
    )


def downgrade() -> None:
    """Restore the per-account volgnummer constraint and drop the month index."""
    op.drop_constraint(op.f("uq_statements_account_id"), "statements", type_="unique")
    op.create_unique_constraint(
        op.f("uq_statements_account_id"), "statements", ["account_id", "volgnummer"]
    )
    op.drop_column("statements", "month_index")
