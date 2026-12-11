"""transfer match membership and gap split

Revision ID: d6f1a4b9c3e8
Revises: c5e0f3a8b2d7
Create Date: 2026-12-11 11:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d6f1a4b9c3e8"
down_revision: str | Sequence[str] | None = "c5e0f3a8b2d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Make "a row is in at most one match, on either side" a database guarantee.

    Every existing match gets two membership rows; the migration fails, naming the rows or
    matches, when an existing match uses one row twice or two matches share a row."""
    bind = op.get_bind()
    same = list(
        bind.execute(
            sa.text("SELECT id FROM transfer_matches WHERE source_id = destination_id ORDER BY id")
        ).scalars()
    )
    if same:
        raise RuntimeError(
            "transfer matches with the same row on both sides: " + ", ".join(map(str, same))
        )
    shared = list(
        bind.execute(
            sa.text(
                """
                SELECT transaction_id FROM (
                    SELECT source_id AS transaction_id FROM transfer_matches
                    UNION ALL
                    SELECT destination_id FROM transfer_matches
                ) sides
                GROUP BY transaction_id HAVING count(*) > 1 ORDER BY transaction_id
                """
            )
        ).scalars()
    )
    if shared:
        raise RuntimeError(
            "transactions in more than one transfer match: " + ", ".join(map(str, shared))
        )

    op.create_table(
        "transfer_match_rows",
        sa.Column("transaction_id", sa.Integer(), nullable=False),
        sa.Column("match_id", sa.Integer(), nullable=False),
        sa.Column("side", sa.String(), nullable=False),
        sa.CheckConstraint(
            "side IN ('source', 'destination')", name=op.f("ck_transfer_match_rows_side")
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            name=op.f("fk_transfer_match_rows_transaction_id_transactions"),
        ),
        sa.ForeignKeyConstraint(
            ["match_id"],
            ["transfer_matches.id"],
            name=op.f("fk_transfer_match_rows_match_id_transfer_matches"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("transaction_id", name=op.f("pk_transfer_match_rows")),
    )
    op.create_index("ix_transfer_match_rows_match_id", "transfer_match_rows", ["match_id"])
    op.execute(
        """
        INSERT INTO transfer_match_rows (transaction_id, match_id, side)
        SELECT source_id, id, 'source' FROM transfer_matches
        UNION ALL
        SELECT destination_id, id, 'destination' FROM transfer_matches
        """
    )
    op.add_column("transfer_matches", sa.Column("gap_split_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_transfer_matches_gap_split_id_transaction_splits"),
        "transfer_matches",
        "transaction_splits",
        ["gap_split_id"],
        ["id"],
    )
    op.create_unique_constraint(
        op.f("uq_transfer_matches_gap_split_id"), "transfer_matches", ["gap_split_id"]
    )
    op.create_check_constraint(
        op.f("ck_transfer_matches_distinct_rows"), "transfer_matches", "source_id <> destination_id"
    )


def downgrade() -> None:
    """Drop the membership table, the gap column and the check.

    Refused while a match has a gap split: old code would misreport it."""
    bind = op.get_bind()
    gaps = list(
        bind.execute(
            sa.text("SELECT id FROM transfer_matches WHERE gap_split_id IS NOT NULL ORDER BY id")
        ).scalars()
    )
    if gaps:
        raise RuntimeError(
            "cannot downgrade while transfer matches have gap splits: " + ", ".join(map(str, gaps))
        )
    op.drop_constraint(op.f("ck_transfer_matches_distinct_rows"), "transfer_matches", type_="check")
    op.drop_constraint(op.f("uq_transfer_matches_gap_split_id"), "transfer_matches", type_="unique")
    op.drop_constraint(
        op.f("fk_transfer_matches_gap_split_id_transaction_splits"),
        "transfer_matches",
        type_="foreignkey",
    )
    op.drop_column("transfer_matches", "gap_split_id")
    op.drop_index("ix_transfer_match_rows_match_id", table_name="transfer_match_rows")
    op.drop_table("transfer_match_rows")
