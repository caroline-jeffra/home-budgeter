"""Pydantic schemas for request and response bodies."""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from app.continuity import ChainBreak
from app.ingest import Disagreement
from app.models import BankName, CategorizedBy, CategoryKind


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


class CategoryCreate(BaseModel):
    """Fields accepted when creating a category."""

    name: str
    parent_id: int | None = None
    is_recurring: bool = False
    kind: CategoryKind = CategoryKind.EXPENSE


class CategoryRead(BaseModel):
    """A category as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    parent_id: int | None
    is_recurring: bool
    kind: CategoryKind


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
    household_member_id: int


class CardRead(BaseModel):
    """A card as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: int
    household_member_id: int
    identifier: str


class CardCreated(CardRead):
    """A new card, with how many already-imported rows it was linked to."""

    linked_transactions: int


class TransactionCreate(BaseModel):
    """Fields accepted when creating a transaction."""

    account_id: int
    booked_on: date
    amount_cents: int
    description: str
    category_id: int | None = None


class TransactionCategorize(BaseModel):
    """The category to give a transaction; null clears it."""

    category_id: int | None


class TransactionRead(BaseModel):
    """A transaction as returned to the client."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: int
    category_id: int | None
    categorized_by: CategorizedBy | None
    booked_on: date
    transacted_on: date
    amount_cents: int
    description: str
    raw_description: str
    card_identifier: str | None
    card_id: int | None


class ImportResult(BaseModel):
    """The outcome of a CSV import."""

    account_id: int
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


class ReconciliationRead(BaseModel):
    """An account's balance chain: whether it is continuous, and where it is not."""

    account_id: int
    continuous: bool
    gaps: list[ChainBreak]
