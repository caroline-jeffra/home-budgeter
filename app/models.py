"""Declarative base and ORM models."""

import enum
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    MetaData,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Base for all ORM models, carries the constraint naming convention."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {datetime: DateTime(timezone=True)}


class PeriodState(enum.StrEnum):
    """Enum for the acceptable state attributes for a budget period."""

    PLANNED = "planned"
    ACTIVE = "active"
    CLOSED = "closed"


class CategorizedBy(enum.StrEnum):
    """Enum for the way that a transaction was categorized."""

    MANUAL = "manual"
    RULE = "rule"


class CategoryKind(enum.StrEnum):
    """What a category's transactions mean for the budget."""

    INCOME = "income"
    EXPENSE = "expense"
    TRANSFER = "transfer"


class MatchType(enum.StrEnum):
    """How a rule's token is compared with a normalized description."""

    EXACT = "exact"
    CONTAINS = "contains"


class BankName(enum.StrEnum):
    """Banks transactions are imported from. The value is the stored `accounts.bank_name`."""

    ABN_AMRO = "abn_amro"
    ICS = "ics"


class ImportJobStatus(enum.StrEnum):
    """Where an import job is: waiting, being run by a worker, or finished either way."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


def _booked_on(context: DefaultExecutionContext) -> date:
    """Default a transaction date to the row's booking date."""
    booked_on: date = context.get_current_parameters()["booked_on"]  # type: ignore[no-untyped-call]
    return booked_on


class BudgetPeriod(Base):
    """A budget period, identified by its month as `YYYY-MM`.

    `YYYY-MM` strings sort chronologically, so "earlier" compares `period`, never `id`.
    At most one period is active."""

    __tablename__ = "budget_periods"
    __table_args__ = (
        CheckConstraint("period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name="period_format"),
        CheckConstraint("expected_income_cents >= 0", name="expected_income_non_negative"),
        Index(
            "uq_budget_periods_one_active",
            "state",
            unique=True,
            postgresql_where=text("state = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    period: Mapped[str] = mapped_column(unique=True)
    expected_income_cents: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[PeriodState] = mapped_column(
        Enum(
            PeriodState,
            native_enum=False,
            create_constraint=True,
            name="period_state",
            values_callable=lambda e: [m.value for m in e],
        )
    )


class BudgetAllocation(Base):
    """What one expense category may spend in one budget period.

    Deleting the period deletes its allocations. Only expense-kind categories are
    allocated, which the application enforces."""

    __tablename__ = "budget_allocations"
    __table_args__ = (
        UniqueConstraint("budget_period_id", "category_id"),
        CheckConstraint("allocated_cents >= 0", name="allocated_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    budget_period_id: Mapped[int] = mapped_column(
        ForeignKey("budget_periods.id", ondelete="CASCADE")
    )
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    allocated_cents: Mapped[int] = mapped_column(BigInteger)


class Account(Base):
    """An account from which transaction data was imported.

    `name` and `iban` are each unique. `iban` is nullable, but NULLs are
    distinct under a unique constraint.
    `bank_name` selects the import profile in `app.ingest`."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    bank_name: Mapped[BankName] = mapped_column(
        Enum(
            BankName,
            native_enum=False,
            create_constraint=True,
            name="bank_name",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    iban: Mapped[str | None] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class HouseholdMember(Base):
    """A person in the household. Members never log in; they only own cards."""

    __tablename__ = "household_members"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Card(Base):
    """A payment card on an account, attributing its transactions to a member.

    `identifier` is what the bank prints on each row: the pass number for
    ABN AMRO (`410`), the last four digits for ICS."""

    __tablename__ = "cards"
    __table_args__ = (UniqueConstraint("account_id", "identifier"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    household_member_id: Mapped[int] = mapped_column(ForeignKey("household_members.id"))
    identifier: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ImportBatch(Base):
    """One batch of transactions from a bank or credit card imported in a single CSV."""

    __tablename__ = "import_batches"
    __table_args__ = (
        UniqueConstraint("account_id", "file_sha256"),
        CheckConstraint("(voided_at IS NULL) = (void_reason IS NULL)", name="void_reason"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    filename: Mapped[str]
    size: Mapped[int]
    file_sha256: Mapped[str]
    raw_bytes: Mapped[bytes] = mapped_column(deferred=True)
    uploaded_at: Mapped[datetime] = mapped_column(server_default=func.now())
    bank_profile: Mapped[BankName] = mapped_column(
        Enum(
            BankName,
            native_enum=False,
            create_constraint=True,
            name="bank_name",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    normalizer_version: Mapped[int]
    rows_read: Mapped[int]
    inserted: Mapped[int]
    skipped: Mapped[int]
    cosmetic_matches: Mapped[int] = mapped_column(server_default="0")
    real_disagreements: Mapped[int] = mapped_column(server_default="0")
    voided_at: Mapped[datetime | None]
    void_reason: Mapped[str | None]


class ImportJob(Base):
    """One accepted CSV upload waiting for, or done with, a background import.

    The raw bytes stay on the row only while it is queued or running, and are never
    loaded unless asked for. `attempts` counts every time a worker started the job and
    fences its outcome writes; `failures` counts the runs that ended in a counted
    failure, capped at 3. Every stored time comes from the database's wall clock."""

    __tablename__ = "import_jobs"
    __table_args__ = (
        CheckConstraint(
            "(raw_bytes IS NOT NULL) = (status IN ('queued', 'running'))",
            name="raw_bytes_while_in_flight",
        ),
        CheckConstraint(
            "(result IS NOT NULL) = (status = 'succeeded') "
            "AND (import_batch_id IS NOT NULL) = (status = 'succeeded')",
            name="result_and_batch_when_succeeded",
        ),
        CheckConstraint("status <> 'failed' OR error IS NOT NULL", name="failed_has_error"),
        CheckConstraint("status <> 'succeeded' OR error IS NULL", name="succeeded_has_no_error"),
        CheckConstraint("failures BETWEEN 0 AND 3", name="failures_in_range"),
        CheckConstraint("status <> 'running' OR claimed_at IS NOT NULL", name="running_is_claimed"),
        Index(
            "uq_import_jobs_in_flight",
            "account_id",
            "file_sha256",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index(
            "ix_import_jobs_in_flight_id",
            "id",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    filename: Mapped[str]
    size: Mapped[int]
    file_sha256: Mapped[str]
    raw_bytes: Mapped[bytes | None] = mapped_column(deferred=True)
    status: Mapped[ImportJobStatus] = mapped_column(
        Enum(
            ImportJobStatus,
            native_enum=False,
            create_constraint=True,
            name="import_job_status",
            values_callable=lambda e: [m.value for m in e],
        ),
        server_default=ImportJobStatus.QUEUED.value,
    )
    attempts: Mapped[int] = mapped_column(server_default="0")
    failures: Mapped[int] = mapped_column(server_default="0")
    run_after: Mapped[datetime] = mapped_column(server_default=func.clock_timestamp())
    claimed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.clock_timestamp())
    finished_at: Mapped[datetime | None]
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


MONTH_INDEX_SQL = "CAST(EXTRACT(YEAR FROM statement_date) AS integer) * 12 + volgnummer - 1"


def month_index(statement_date: date, volgnummer: int) -> int:
    """A statement's place in the account's sequence: `MONTH_INDEX_SQL` in Python.

    The volgnummer restarts at 1 each January and December's is 12, so the year and the number
    together place a statement, and neighbours differ by one across a new year too."""
    return statement_date.year * 12 + volgnummer - 1


class Statement(Base):
    """One card statement, imported once per account by its year and sequence number.

    Amounts are stored as printed: totals are unsigned, balances are signed
    with a negative amount owed."""

    __tablename__ = "statements"
    __table_args__ = (UniqueConstraint("account_id", "month_index"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    import_batch_id: Mapped[int] = mapped_column(ForeignKey("import_batches.id"))
    volgnummer: Mapped[int]
    statement_date: Mapped[date]
    month_index: Mapped[int] = mapped_column(Computed(MONTH_INDEX_SQL, persisted=True))
    previous_balance_cents: Mapped[int] = mapped_column(BigInteger)
    payments_total_cents: Mapped[int] = mapped_column(BigInteger)
    spending_total_cents: Mapped[int] = mapped_column(BigInteger)
    new_balance_cents: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class IdempotencyKey(Base):
    """A client-supplied Idempotency-Key and the response saved for it."""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(primary_key=True)
    request_hash: Mapped[str]
    status_code: Mapped[int | None]
    response_body: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Transaction(Base):
    """One transaction from a bank or credit card import.

    `transacted_on` is the date budgeting uses: the purchase date for card
    rows, the booking date otherwise. `card_identifier` is kept even when no
    `Card` matches it yet, so adding the card later can link the row."""

    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "booked_on", "balance_after_cents", "amount_cents", "occurrence"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id"))
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    booked_on: Mapped[date]
    transacted_on: Mapped[date] = mapped_column(default=_booked_on)
    card_identifier: Mapped[str | None]
    card_id: Mapped[int | None] = mapped_column(ForeignKey("cards.id"))
    amount_cents: Mapped[int] = mapped_column(BigInteger)
    balance_before_cents: Mapped[int | None] = mapped_column(BigInteger)
    balance_after_cents: Mapped[int | None] = mapped_column(BigInteger)
    categorized_by: Mapped[CategorizedBy | None] = mapped_column(
        Enum(
            CategorizedBy,
            native_enum=False,
            create_constraint=True,
            name="categorized_by",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    description: Mapped[str]
    raw_description: Mapped[str]
    normalizer_version: Mapped[int]
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batches.id"))
    line_no: Mapped[int | None]
    occurrence: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    splits: Mapped[list["TransactionSplit"]] = relationship(back_populates="transaction")


class Category(Base):
    """A budget category. `kind` says whether it is income, spending or a transfer.

    `archived_at` is when it was deactivated; null means active."""

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    name: Mapped[str] = mapped_column(unique=True)
    is_recurring: Mapped[bool] = mapped_column(default=False)
    kind: Mapped[CategoryKind] = mapped_column(
        Enum(
            CategoryKind,
            native_enum=False,
            create_constraint=True,
            name="category_kind",
            values_callable=lambda e: [m.value for m in e],
        ),
        default=CategoryKind.EXPENSE,
        server_default=CategoryKind.EXPENSE.value,
    )
    archived_at: Mapped[datetime | None]


class CategoryRule(Base):
    """Gives a category to transactions whose normalized description matches a token.

    `source_transaction_id` is the row the rule was confirmed against, so the
    token can be re-derived from that row's raw text when the normalizer changes.
    `normalizer_version` is the version of the normalizer that produced the token."""

    __tablename__ = "category_rules"
    __table_args__ = (
        UniqueConstraint("match_token", "match_type"),
        CheckConstraint("match_token <> ''", name="match_token_not_empty"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int] = mapped_column(ForeignKey("categories.id"))
    match_token: Mapped[str]
    match_type: Mapped[MatchType] = mapped_column(
        Enum(
            MatchType,
            native_enum=False,
            create_constraint=True,
            name="match_type",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    times_applied: Mapped[int] = mapped_column(default=0, server_default="0")
    source_transaction_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id"))
    normalizer_version: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class TransactionSplit(Base):
    """A portion of a transaction. A split with no category is the transaction's remainder.

    The database refuses, at commit, a transaction whose splits do not add up to it, and
    a second remainder."""

    __tablename__ = "transaction_splits"
    __table_args__ = (
        Index("ix_transaction_splits_transaction_id", "transaction_id"),
        Index(
            "uq_transaction_splits_one_remainder",
            "transaction_id",
            unique=True,
            postgresql_where=text("category_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"))
    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"))
    amount_cents: Mapped[int] = mapped_column(BigInteger)

    transaction: Mapped[Transaction] = relationship(back_populates="splits")


class TransferMatch(Base):
    """A pair of transactions representing a transfer of funds between owned accounts.

    `source_id` is the outflow, `destination_id` the inflow. When the two amounts differ, the
    gap is a split on the larger-magnitude row, `gap_split_id`, and counts in the budget; the
    rest of both rows is excluded. The membership rows below make "a row is in at most one
    match" a database guarantee."""

    __tablename__ = "transfer_matches"
    __table_args__ = (
        UniqueConstraint("source_id", "destination_id"),
        CheckConstraint("source_id <> destination_id", name="distinct_rows"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"))
    destination_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"))
    gap_split_id: Mapped[int | None] = mapped_column(
        ForeignKey("transaction_splits.id"), unique=True
    )


class TransferMatchRow(Base):
    """One side of a transfer match. The primary key keeps a row in one match at most.

    Deleting the match deletes its membership rows."""

    __tablename__ = "transfer_match_rows"
    __table_args__ = (
        CheckConstraint("side IN ('source', 'destination')", name="side"),
        Index("ix_transfer_match_rows_match_id", "match_id"),
    )

    transaction_id: Mapped[int] = mapped_column(ForeignKey("transactions.id"), primary_key=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("transfer_matches.id", ondelete="CASCADE"))
    side: Mapped[str]
