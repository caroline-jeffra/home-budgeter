"""category kind

Revision ID: 7c1e5d0b9a42
Revises: 2f76a06e2b09
Create Date: 2026-12-09 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c1e5d0b9a42"
down_revision: str | Sequence[str] | None = "2f76a06e2b09"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Mark each category as income, expense or transfer; existing ones become expenses."""
    op.add_column(
        "categories",
        sa.Column(
            "kind",
            sa.Enum(
                "income",
                "expense",
                "transfer",
                name="category_kind",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="expense",
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop the category kind."""
    op.drop_column("categories", "kind")
