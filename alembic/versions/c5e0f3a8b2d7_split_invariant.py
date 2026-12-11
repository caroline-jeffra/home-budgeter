"""database invariant for splits

Revision ID: c5e0f3a8b2d7
Revises: b4d9e2f7a1c6
Create Date: 2026-12-11 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5e0f3a8b2d7"
down_revision: str | Sequence[str] | None = "b4d9e2f7a1c6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _refuse_if_any(query: str, problem: str) -> None:
    """Fail the migration naming every transaction id the query returns."""
    ids = list(op.get_bind().execute(sa.text(query)).scalars())
    if ids:
        raise RuntimeError(f"{problem}: " + ", ".join(map(str, ids)))


def upgrade() -> None:
    """Refuse, at commit, a transaction whose splits do not add up to it.

    A zero-amount row has exactly one split of zero. Any other row has at least one split,
    each nonzero and of the row's sign, summing to the row's amount. A row that no longer
    exists is not checked, so a void may delete splits and then rows. A transaction has at
    most one remainder: a split with no category.

    Rows already stored are checked first, so a legacy row that breaks either rule fails the
    migration naming its id instead of failing a later write."""
    _refuse_if_any(
        """
        SELECT t.id FROM transactions t
        LEFT JOIN transaction_splits s ON s.transaction_id = t.id
        GROUP BY t.id, t.amount_cents
        HAVING NOT CASE
            WHEN t.amount_cents = 0 THEN
                count(s.id) = 1 AND coalesce(sum(s.amount_cents), 0) = 0
            ELSE
                count(s.id) >= 1
                AND coalesce(sum(s.amount_cents), 0) = t.amount_cents
                AND count(s.id) FILTER (
                    WHERE s.amount_cents = 0 OR (s.amount_cents > 0) <> (t.amount_cents > 0)
                ) = 0
        END
        ORDER BY t.id
        """,
        "transactions whose splits do not add up",
    )
    _refuse_if_any(
        """
        SELECT transaction_id FROM transaction_splits WHERE category_id IS NULL
        GROUP BY transaction_id HAVING count(*) > 1 ORDER BY transaction_id
        """,
        "transactions with more than one uncategorized split",
    )
    op.execute(
        """
        CREATE FUNCTION check_transaction_splits(tid bigint) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE
            row_amount bigint;
            n integer;
            total bigint;
            bad integer;
        BEGIN
            SELECT amount_cents INTO row_amount FROM transactions WHERE id = tid;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            SELECT count(*),
                   coalesce(sum(amount_cents), 0),
                   count(*) FILTER (
                       WHERE amount_cents = 0 OR (amount_cents > 0) <> (row_amount > 0)
                   )
              INTO n, total, bad
              FROM transaction_splits WHERE transaction_id = tid;
            IF row_amount = 0 THEN
                IF n = 1 AND total = 0 THEN
                    RETURN;
                END IF;
            ELSIF n >= 1 AND bad = 0 AND total = row_amount THEN
                RETURN;
            END IF;
            RAISE EXCEPTION
                'splits of transaction % do not add up: % splits, % of % cents, % unusable',
                tid, n, total, row_amount, bad
                USING ERRCODE = 'check_violation';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION transaction_splits_check() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP IN ('INSERT', 'UPDATE') THEN
                PERFORM check_transaction_splits(NEW.transaction_id);
            END IF;
            IF TG_OP IN ('UPDATE', 'DELETE') THEN
                PERFORM check_transaction_splits(OLD.transaction_id);
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION transactions_check_splits() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM check_transaction_splits(NEW.id);
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER transaction_splits_sum
        AFTER INSERT OR UPDATE OF amount_cents, transaction_id OR DELETE ON transaction_splits
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION transaction_splits_check()
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER transactions_have_splits
        AFTER INSERT ON transactions
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION transactions_check_splits()
        """
    )
    op.create_index(
        "uq_transaction_splits_one_remainder",
        "transaction_splits",
        ["transaction_id"],
        unique=True,
        postgresql_where="category_id IS NULL",
    )


def downgrade() -> None:
    """Drop the triggers, the functions and the remainder index; the splits stay."""
    op.drop_index("uq_transaction_splits_one_remainder", table_name="transaction_splits")
    op.execute("DROP TRIGGER transactions_have_splits ON transactions")
    op.execute("DROP TRIGGER transaction_splits_sum ON transaction_splits")
    op.execute("DROP FUNCTION transactions_check_splits()")
    op.execute("DROP FUNCTION transaction_splits_check()")
    op.execute("DROP FUNCTION check_transaction_splits(bigint)")
