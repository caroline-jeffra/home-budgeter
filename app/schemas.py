"""Pydantic schemas for request and response bodies."""

from datetime import date, datetime
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.continuity import ChainBreak
from app.errors import ErrorCode, ErrorDetails
from app.ingest import MAX_CENTS, Disagreement
from app.models import (
    BankName,
    CategorizedBy,
    CategoryKind,
    ImportJobStatus,
    MatchType,
    PeriodState,
)

MAX_ID = 2**31 - 1

Id = Annotated[int, Field(ge=1, le=MAX_ID)]
"""A row id: anything outside the database's integer range can match nothing."""
Cents = Annotated[int, Field(ge=-MAX_CENTS, le=MAX_CENTS)]
"""An amount in cents that fits the database's bigint columns."""

from app.models import BankName


class AccountCreate(BaseModel):
    """Fields accepted when creating an account."""

    name: str
    bank_name: BankName
    iban: str | None = None


class AccountRead(BaseModel):
    """An account as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    bank_name: BankName
    iban: str | None


# Compared exactly and never trimmed; a NUL cannot be stored in Postgres text.
CategoryName = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[^\x00]*$")
]


class CategoryCreate(BaseModel):
    """Fields accepted when creating a category."""

    name: CategoryName
    parent_id: Id | None = None
    is_recurring: bool = False
    kind: CategoryKind = CategoryKind.EXPENSE


class CategoryRead(BaseModel):
    """A category as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    parent_id: Id | None
    is_recurring: bool
    kind: CategoryKind
    archived_at: datetime | None


class CategoryUpdate(BaseModel):
    """Fields a category edit accepts, at least one of them; anything else is a 422.

    `archived` true deactivates the category and false reactivates it."""

    model_config = ConfigDict(extra="forbid")

    name: CategoryName | None = None
    is_recurring: bool | None = None
    archived: bool | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if self.name is None and self.is_recurring is None and self.archived is None:
            raise ValueError("send at least one of name, is_recurring or archived, not null")
        return self


class HouseholdMemberCreate(BaseModel):
    """Fields accepted when creating a household member."""

    name: str = Field(min_length=1)


class HouseholdMemberRead(BaseModel):
    """A household member as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


class CardCreate(BaseModel):
    """Fields accepted when adding a card to an account.

    `identifier` is the digits the bank prints on each row: the pass number
    for ABN AMRO, the last four digits for ICS."""

    identifier: str = Field(pattern=r"^\d{3,4}$")
    household_member_id: Id


class CardRead(BaseModel):
    """A card as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: Id
    household_member_id: Id
    identifier: str


class CardCreated(CardRead):
    """A new card, with how many already-imported rows it was linked to."""

    linked_transactions: int


class TransactionCreate(BaseModel):
    """Fields accepted when creating a transaction."""

    account_id: Id
    booked_on: date
    amount_cents: Cents
    description: str
    category_id: Id | None = None


class CategoryRuleCreate(BaseModel):
    """Fields accepted when creating a rule. `match_token` is normalized before it is stored."""

    category_id: Id
    match_token: str
    match_type: MatchType = MatchType.CONTAINS


class CategoryRuleRead(BaseModel):
    """A rule as returned to the client.

    `active` is false while the rule's category is deactivated, when it categorizes nothing."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    category_id: Id
    match_token: str
    match_type: MatchType
    times_applied: int
    source_transaction_id: int | None
    active: bool


class RulesApplied(BaseModel):
    """How many uncategorized transactions a rule run categorized."""

    categorized: int


class TransactionCategorize(BaseModel):
    """The category to give a transaction; null clears it.

    With a category, `learn` (default true) also saves an exact rule on the
    row's normalized description and applies the rules to the other rows."""

    category_id: Id | None
    learn: bool = True


class BulkCategorize(BaseModel):
    """One category for up to 500 transactions; a null category clears them.

    With a category, `learn` (default true) saves an exact rule per distinct description.
    Any other field is a 422, so a misspelled `learn` is not silently ignored."""

    model_config = ConfigDict(extra="forbid")

    transaction_ids: Annotated[list[Id], Field(min_length=1, max_length=500)]
    category_id: Id | None
    learn: bool = True

    @field_validator("transaction_ids")
    @classmethod
    def _no_repeats(cls, ids: list[int]) -> list[int]:
        if len(set(ids)) != len(ids):
            raise ValueError("transaction_ids must not repeat an id")
        return ids


class BulkCategorized(BaseModel):
    """How a bulk categorization went.

    `categorized` counts the rows in the request, `rule_ids` the rules it learned, and
    `also_categorized` the rows outside the request that those rules took in that run."""

    categorized: int
    rule_ids: list[int]
    also_categorized: int


class TransactionRead(BaseModel):
    """A transaction as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: Id
    category_id: Id | None
    categorized_by: CategorizedBy | None
    booked_on: date
    transacted_on: date
    amount_cents: Cents
    description: str
    raw_description: str
    card_identifier: str | None
    card_id: int | None


class TransactionCategorized(TransactionRead):
    """A categorized transaction, with the rule it taught and how many other rows that rule took.

    `rule_id` is null when nothing was learned; `also_categorized` counts only the
    rows the learned rule categorized in that run."""

    rule_id: int | None
    also_categorized: int


# Years 1900-2199: every key maps to a real calendar month, and so does the month after it.
PERIOD_PATTERN = r"^(19|20|21)[0-9]{2}-(0[1-9]|1[0-2])$"
PeriodKey = Annotated[str, StringConstraints(pattern=PERIOD_PATTERN)]


class BudgetPeriodCreate(BaseModel):
    """Fields accepted when creating a budget period; `period` is a `YYYY-MM` key."""

    period: PeriodKey
    expected_income_cents: Cents = 0


class BudgetPeriodUpdate(BaseModel):
    """The expected income to set on a budget period."""

    expected_income_cents: Cents


class BudgetPeriodRead(BaseModel):
    """A budget period as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    period: str
    state: PeriodState
    expected_income_cents: Cents


class AllocationRead(BaseModel):
    """What one category is allocated in a period."""

    model_config = ConfigDict(from_attributes=True)

    category_id: Id
    allocated_cents: Cents


class AllocationSet(BaseModel):
    """The amount to allocate to a category in a period."""

    allocated_cents: Cents


class BudgetPeriodDetail(BudgetPeriodRead):
    """A period with its allocations, their total, and whether they sum to expected income."""

    allocations: list[AllocationRead]
    allocated_total_cents: int
    balanced: bool


class BudgetPeriodActivated(BudgetPeriodDetail):
    """An activated period, with the keys of the earlier periods its activation closed."""

    closed_periods: list[str]


class IncomeStatus(BaseModel):
    """Income in a month against what was expected; variance is actual minus expected."""

    expected_cents: int
    actual_cents: int
    variance_cents: int


class EnvelopeStatus(BaseModel):
    """One expense category in a month. `spent_cents` is the negated sum of its rows, so a
    refund lowers it; variance is allocated minus spent."""

    category_id: Id
    name: str
    allocated_cents: Cents
    spent_cents: int
    variance_cents: int


class UncategorizedStatus(BaseModel):
    """Rows in a month with no category. Both amounts are positive: money in and money out."""

    count: int
    inflow_cents: int
    outflow_cents: int


class UnmatchedCardPayment(BaseModel):
    """An ABN AMRO payment to ICS that is on no transfer match."""

    transaction_id: Id
    account_id: Id
    booked_on: date
    amount_cents: int


class BudgetStatus(BaseModel):
    """How a month stands, computed from its transactions by transaction date.

    `provisional` is true while a card statement that covers the month's spending may still be
    missing: for an ICS account with a statement, the month is provisional until the first
    statement dated after it is stored, is either at least 7 days after the month's end or
    followed by the next statement, and follows a stored statement or is the account's first.
    A month with no such account is never provisional. `unmatched_card_payments` lists the
    month's ABN AMRO payments to ICS, by transaction date, that are on no transfer match."""

    period: str
    state: PeriodState
    income: IncomeStatus
    envelopes: list[EnvelopeStatus]
    uncategorized: UncategorizedStatus
    excluded_transfer_rows: int
    allocated_total_cents: int
    balanced: bool
    provisional: bool
    unmatched_card_payments: list[UnmatchedCardPayment]


class ImportResult(BaseModel):
    """The outcome of a CSV or statement import.

    `volgnummer` is the statement's sequence number, null for a CSV. `transfers_matched` counts
    the ICS payments this import matched as transfers, and `unmatched_card_payment_count` the
    ABN AMRO payments to ICS still unmatched after it, counted now even on an
    `already_imported` result. For a statement, `gaps_opened` and `gaps_closed` are null and
    `disagreements` is empty: its rows carry no running balance."""

    account_id: Id
    rows_read: int
    inserted: int
    skipped: int
    batch_id: int
    already_imported: bool
    gaps_opened: list[ChainBreak] | None
    gaps_closed: list[ChainBreak] | None
    cosmetic_matches: int
    real_disagreements: int
    disagreements: list[Disagreement] | None
    categorized: int
    volgnummer: int | None = None
    transfers_matched: int = 0
    unmatched_card_payment_count: int = 0


class ImportJobError(BaseModel):
    """Why an import job failed: the error body the import would have answered, and its status."""

    status: int
    code: ErrorCode
    message: str
    details: ErrorDetails


class ImportJobRead(BaseModel):
    """An import job as returned to the client, never with the file's bytes.

    `result` holds exactly what the import answered, `error` why it failed. Both are read
    with today's schemas, so a field added to `ImportResult` later must be optional."""

    model_config = ConfigDict(from_attributes=True)

    id: Id
    account_id: Id
    filename: str
    size: int
    status: ImportJobStatus
    attempts: int
    failures: int
    created_at: datetime
    claimed_at: datetime | None
    finished_at: datetime | None
    batch_id: int | None = Field(validation_alias="import_batch_id")
    result: ImportResult | None
    error: ImportJobError | None


class ReconciliationRead(BaseModel):
    """An account's balance chain: whether it is continuous, and where it is not."""

    account_id: Id
    continuous: bool
    gaps: list[ChainBreak]


class SplitCreate(BaseModel):
    """A categorized split carved out of a transaction's remainder."""

    model_config = ConfigDict(extra="forbid")

    category_id: Id
    amount_cents: Cents


class SplitUpdate(BaseModel):
    """Fields a split edit accepts, at least one of them; neither may be null.

    The amount is signed like the transaction. A remainder's amount cannot be edited, but
    giving the remainder a category makes it an ordinary split."""

    model_config = ConfigDict(extra="forbid")

    amount_cents: Cents | None = None
    category_id: Id | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one of amount_cents or category_id")
        for name in self.model_fields_set:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class SplitRead(BaseModel):
    """One portion of a transaction. The remainder is the one split with no category."""

    id: int
    category_id: Id | None
    amount_cents: Cents
    is_remainder: bool


class TransactionSplitsRead(BaseModel):
    """A transaction with all its splits, as every split endpoint answers.

    `transfer_match_id` is the match the transaction is on, if any; its splits are then
    owned by the match and cannot be written."""

    transaction: TransactionRead
    splits: list[SplitRead]
    transfer_match_id: int | None


class TransferMatchCreate(BaseModel):
    """Two transactions to match as one transfer: `source_id` the outflow, `destination_id` the
    inflow, in different accounts.

    When the amounts differ in size, `gap_category_id` names the category the gap is counted
    in, and it is a 422 to leave it out; on equal amounts it is a 422 to send it."""

    model_config = ConfigDict(extra="forbid")

    source_id: Id
    destination_id: Id
    gap_category_id: Id | None = None

    @model_validator(mode="after")
    def _two_different_rows(self) -> Self:
        if self.source_id == self.destination_id:
            raise ValueError("source_id and destination_id must be different transactions")
        return self


class TransferMatchRead(BaseModel):
    """A transfer match as returned to the client.

    The gap split, when there is one, sits on the larger-magnitude row and counts in
    `gap_category_id`. `gap_cents` is that split's signed amount, 0 without a gap."""

    id: int
    source_id: Id
    destination_id: Id
    source_amount_cents: Cents
    destination_amount_cents: Cents
    gap_split_id: Id | None
    gap_cents: Cents
    gap_category_id: Id | None


class TransactionPage(BaseModel):
    """One page of transactions, newest first, and the cursor of the next page."""

    items: list[TransactionRead]
    next_cursor: str | None


class ImportJobPage(BaseModel):
    """One page of import jobs, newest first, and the cursor of the next page."""

    items: list[ImportJobRead]
    next_cursor: str | None


class TransferMatchPage(BaseModel):
    """One page of transfer matches, oldest first, and the cursor of the next page."""

    items: list[TransferMatchRead]
    next_cursor: str | None
