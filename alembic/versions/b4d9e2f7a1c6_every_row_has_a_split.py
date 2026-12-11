"""every row has a matching split

Revision ID: b4d9e2f7a1c6
Revises: 6e2b8f4a1c93
Create Date: 2026-12-11 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4d9e2f7a1c6"
down_revision: str | Sequence[str] | None = "6e2b8f4a1c93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Index the splits by transaction, then repair and backfill them.

    A row with exactly one split takes that split's amount and category from the row (the
    row wins: the rule run and categorize write the row first), except that an undecided row
    with no category first takes its split's category, so none is lost. A row with several
    splits gets a null category. A row with no split gets one full-amount split. Several
    splits that do not sum to the row's amount fail the migration."""
    bind = op.get_bind()
    broken = bind.execute(
        sa.text(
            """
            SELECT t.id FROM transactions t
            JOIN transaction_splits s ON s.transaction_id = t.id
            GROUP BY t.id, t.amount_cents
            HAVING count(*) > 1 AND sum(s.amount_cents) <> t.amount_cents
            ORDER BY t.id
            """
        )
    ).scalars()
    ids = list(broken)
    if ids:
        raise RuntimeError(
            "transactions with several splits that do not sum to their amount: "
            + ", ".join(map(str, ids))
        )

    op.create_index(
        "ix_transaction_splits_transaction_id", "transaction_splits", ["transaction_id"]
    )
    # A row nobody decided, whose only split carries a category, takes the split's category
    # rather than losing it; a row a person cleared stays cleared.
    op.execute(
        """
        UPDATE transactions t
        SET category_id = s.category_id, categorized_by = 'manual'
        FROM transaction_splits s
        WHERE s.transaction_id = t.id
          AND t.category_id IS NULL AND t.categorized_by IS NULL AND s.category_id IS NOT NULL
          AND (SELECT count(*) FROM transaction_splits o WHERE o.transaction_id = t.id) = 1
        """
    )
    # A row with several splits has no single category.
    op.execute(
        """
        UPDATE transactions t SET category_id = NULL
        WHERE t.category_id IS NOT NULL
          AND (SELECT count(*) FROM transaction_splits o WHERE o.transaction_id = t.id) > 1
        """
    )
    op.execute(
        """
        UPDATE transaction_splits s
        SET amount_cents = t.amount_cents, category_id = t.category_id
        FROM transactions t
        WHERE s.transaction_id = t.id
          AND (SELECT count(*) FROM transaction_splits o WHERE o.transaction_id = t.id) = 1
          AND (s.amount_cents IS DISTINCT FROM t.amount_cents
               OR s.category_id IS DISTINCT FROM t.category_id)
        """
    )
    op.execute(
        """
        INSERT INTO transaction_splits (transaction_id, category_id, amount_cents)
        SELECT t.id, t.category_id, t.amount_cents FROM transactions t
        WHERE NOT EXISTS (SELECT 1 FROM transaction_splits s WHERE s.transaction_id = t.id)
        """
    )


def downgrade() -> None:
    """Drop the index; refuse while a row has two or more splits, which old code would misreport.

    The splits stay."""
    bind = op.get_bind()
    ids = list(
        bind.execute(
            sa.text(
                """
                SELECT transaction_id FROM transaction_splits
                GROUP BY transaction_id HAVING count(*) > 1 ORDER BY transaction_id
                """
            )
        ).scalars()
    )
    if ids:
        raise RuntimeError(
            "cannot downgrade while transactions have two or more splits: "
            + ", ".join(map(str, ids))
        )
    op.drop_index("ix_transaction_splits_transaction_id", table_name="transaction_splits")
