"""category rules

Revision ID: 9b3f2a6d4e15
Revises: 7c1e5d0b9a42
Create Date: 2026-12-09 22:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9b3f2a6d4e15"
down_revision: str | Sequence[str] | None = "7c1e5d0b9a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the rules that categorize transactions by description."""
    op.create_table(
        "category_rules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("match_token", sa.String(), nullable=False),
        sa.Column(
            "match_type",
            sa.Enum(
                "exact", "contains", name="match_type", native_enum=False, create_constraint=True
            ),
            nullable=False,
        ),
        sa.Column("times_applied", sa.Integer(), server_default="0", nullable=False),
        sa.Column("source_transaction_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_category_rules_category_id_categories"),
        ),
        sa.ForeignKeyConstraint(
            ["source_transaction_id"],
            ["transactions.id"],
            name=op.f("fk_category_rules_source_transaction_id_transactions"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_category_rules")),
        sa.UniqueConstraint(
            "match_token", "match_type", name=op.f("uq_category_rules_match_token")
        ),
    )


def downgrade() -> None:
    """Drop the rules table."""
    op.drop_table("category_rules")
