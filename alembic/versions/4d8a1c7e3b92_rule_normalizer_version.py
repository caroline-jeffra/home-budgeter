"""rule normalizer version

Revision ID: 4d8a1c7e3b92
Revises: 9b3f2a6d4e15
Create Date: 2026-12-09 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4d8a1c7e3b92"
down_revision: str | Sequence[str] | None = "9b3f2a6d4e15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Record which normalizer produced each rule's token, and refuse an empty token."""
    op.add_column("category_rules", sa.Column("normalizer_version", sa.Integer(), nullable=True))
    # A learned rule's token is its source row's description, so it shares that row's version.
    op.execute(
        """
        UPDATE category_rules
        SET normalizer_version = COALESCE(
            (
                SELECT transactions.normalizer_version
                FROM transactions
                WHERE transactions.id = category_rules.source_transaction_id
            ),
            1
        )
        """
    )
    op.alter_column("category_rules", "normalizer_version", nullable=False)
    op.create_check_constraint(
        op.f("ck_category_rules_match_token_not_empty"),
        "category_rules",
        sa.column("match_token") != "",
    )


def downgrade() -> None:
    """Drop the version column and the empty-token check."""
    op.drop_constraint(
        op.f("ck_category_rules_match_token_not_empty"), "category_rules", type_="check"
    )
    op.drop_column("category_rules", "normalizer_version")
