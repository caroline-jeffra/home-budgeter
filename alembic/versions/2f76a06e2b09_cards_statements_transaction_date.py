"""cards, statements and transaction date

Revision ID: 2f76a06e2b09
Revises: 51d8488c08da
Create Date: 2026-12-09 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "2f76a06e2b09"
down_revision: str | Sequence[str] | None = "51d8488c08da"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BANK_NAME_TABLES = (("accounts", "bank_name"), ("import_batches", "bank_profile"))

_IMMUTABLE_BEFORE = (
    "account_id",
    "booked_on",
    "amount_cents",
    "balance_before_cents",
    "balance_after_cents",
    "raw_description",
    "import_batch_id",
    "line_no",
    "occurrence",
)
_IMMUTABLE_AFTER = (*_IMMUTABLE_BEFORE, "transacted_on")


def _rebuild_bank_name_checks(values: list[str]) -> None:
    """Replace the CHECK behind the BankName enum on both tables that store it."""
    for table, column in _BANK_NAME_TABLES:
        op.drop_constraint(op.f(f"ck_{table}_bank_name"), table, type_="check")
        op.create_check_constraint(
            op.f(f"ck_{table}_bank_name"), table, sa.column(column).in_(values)
        )


def _rebuild_money_trigger(columns: tuple[str, ...]) -> None:
    """Recreate the immutability trigger over `columns`."""
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    op.execute("DROP TRIGGER transactions_money_immutable ON transactions")
    op.execute(
        f"""
        CREATE TRIGGER transactions_money_immutable
        BEFORE UPDATE OF {", ".join(columns)}
        ON transactions
        FOR EACH ROW
        WHEN (({old}) IS DISTINCT FROM ({new}))
        EXECUTE FUNCTION transactions_append_only()
        """
    )


def upgrade() -> None:
    """Add members, cards and statements; give transactions a card and a transaction date."""
    op.create_table(
        "household_members",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_household_members")),
        sa.UniqueConstraint("name", name=op.f("uq_household_members_name")),
    )
    op.create_table(
        "cards",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("household_member_id", sa.Integer(), nullable=False),
        sa.Column("identifier", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], name=op.f("fk_cards_account_id_accounts")
        ),
        sa.ForeignKeyConstraint(
            ["household_member_id"],
            ["household_members.id"],
            name=op.f("fk_cards_household_member_id_household_members"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cards")),
        sa.UniqueConstraint("account_id", "identifier", name=op.f("uq_cards_account_id")),
    )
    op.create_table(
        "statements",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("import_batch_id", sa.Integer(), nullable=False),
        sa.Column("volgnummer", sa.Integer(), nullable=False),
        sa.Column("statement_date", sa.Date(), nullable=False),
        sa.Column("previous_balance_cents", sa.BigInteger(), nullable=False),
        sa.Column("payments_total_cents", sa.BigInteger(), nullable=False),
        sa.Column("spending_total_cents", sa.BigInteger(), nullable=False),
        sa.Column("new_balance_cents", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], name=op.f("fk_statements_account_id_accounts")
        ),
        sa.ForeignKeyConstraint(
            ["import_batch_id"],
            ["import_batches.id"],
            name=op.f("fk_statements_import_batch_id_import_batches"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_statements")),
        sa.UniqueConstraint("account_id", "volgnummer", name=op.f("uq_statements_account_id")),
    )

    op.add_column("transactions", sa.Column("transacted_on", sa.Date(), nullable=True))
    op.add_column("transactions", sa.Column("card_identifier", sa.String(), nullable=True))
    op.add_column("transactions", sa.Column("card_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_transactions_card_id_cards"), "transactions", "cards", ["card_id"], ["id"]
    )
    # Neither backfilled column is in the immutability trigger yet, so these pass it.
    op.execute("UPDATE transactions SET transacted_on = booked_on")
    op.execute(
        r"""
        UPDATE transactions
        SET card_identifier = substring(raw_description from '(?<![A-Za-z])PAS(\d{3})(?!\d)')
        FROM accounts
        WHERE accounts.id = transactions.account_id AND accounts.bank_name = 'abn_amro'
        """
    )
    op.alter_column("transactions", "transacted_on", nullable=False)

    _rebuild_money_trigger(_IMMUTABLE_AFTER)
    _rebuild_bank_name_checks(["abn_amro", "ics"])


def downgrade() -> None:
    """Drop the card and statement schema. Fails while any ICS account or batch exists."""
    _rebuild_bank_name_checks(["abn_amro"])
    _rebuild_money_trigger(_IMMUTABLE_BEFORE)
    op.drop_constraint(op.f("fk_transactions_card_id_cards"), "transactions", type_="foreignkey")
    op.drop_column("transactions", "card_id")
    op.drop_column("transactions", "card_identifier")
    op.drop_column("transactions", "transacted_on")
    op.drop_table("statements")
    op.drop_table("cards")
    op.drop_table("household_members")
