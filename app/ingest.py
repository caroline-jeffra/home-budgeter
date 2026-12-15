"""Ingestion: a lazy pipeline to parse, normalize, dedup then persist.

Each source has its own parse step emitting `ParsedRow`s: `parse` for CSV exports
here, PDF statements and bank API syncs in their own modules. `import_parsed`
is the shared tail every source feeds."""

import csv
import io
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from itertools import batched

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Account, BankName, Card, Transaction, TransactionSplit

MAX_CENTS = 2**63 - 1
"""The largest amount in cents the database's bigint columns hold."""


class CsvFormatError(Exception):
    """A CSV file that cannot be read: bad CSV, row shape, column, amount or date.

    The message is built from line numbers and column names, never from the file's own text."""


class UnsupportedProfile(Exception):
    """A bank profile the importer cannot run, such as one with no running balance."""


def _date_yyyymmdd(raw: str) -> date:
    """Convert a date like '20260315' to a date object; anything else is a `CsvFormatError`."""
    try:
        return datetime.strptime(raw.strip(), "%Y%m%d").date()
    except ValueError as exc:
        raise CsvFormatError("the date is not in YYYYMMDD format") from exc


@dataclass(frozen=True)
class ImportProfile:
    """How one bank's export maps onto ParsedRow."""

    name: str
    delimiter: str
    fallback_encoding: str | None
    has_header: bool
    booked_on: int
    amount: int
    balance_before: int | None
    balance_after: int | None
    description: int
    parse_date: Callable[[str], date]
    decimal_separator: str
    thousands_separator: str | None
    card_pattern: re.Pattern[str] | None = None
    """Finds the paying card in a description; group 1 is the card identifier."""

    @property
    def amount_pattern(self) -> re.Pattern[str]:
        """What a valid amount looks like: optional sign, whole part, up to two decimals."""
        whole = r"\d+"
        if self.thousands_separator is not None:
            group = re.escape(self.thousands_separator)
            whole = rf"(?:\d{{1,3}}(?:{group}\d{{3}})+|\d+)"
        point = re.escape(self.decimal_separator)
        return re.compile(rf"[+-]?{whole}(?:{point}\d{{1,2}})?")


ABN_AMRO = ImportProfile(
    name="ABN AMRO",
    delimiter=",",
    fallback_encoding="cp1252",
    has_header=True,
    booked_on=2,
    amount=6,
    balance_before=4,
    balance_after=5,
    description=7,
    parse_date=_date_yyyymmdd,
    decimal_separator=".",
    thousands_separator=None,
    # The pass number closes a card payment's description: "...,PAS410".
    card_pattern=re.compile(r"(?<![A-Za-z])PAS(\d{3})(?!\d)"),
)

PROFILES: dict[BankName, ImportProfile] = {BankName.ABN_AMRO: ABN_AMRO}
STATEMENT_BANKS: frozenset[BankName] = frozenset({BankName.ICS})
"""Banks imported from PDF statements, which have no CSV profile."""
if set(PROFILES) | STATEMENT_BANKS != set(BankName) or set(PROFILES) & STATEMENT_BANKS:
    raise RuntimeError(
        "every BankName needs exactly one of an ImportProfile or a STATEMENT_BANKS entry"
    )


def parse_cents(raw: str, profile: ImportProfile) -> int:
    """Convert an amount in `profile`'s format, like '-1.234,56', to cents."""
    value = raw.strip()
    if not profile.amount_pattern.fullmatch(value):
        raise CsvFormatError(f"amount {raw!r} is not in {profile.name}'s format")
    if profile.thousands_separator is not None:
        value = value.replace(profile.thousands_separator, "")
    value = value.replace(profile.decimal_separator, ".")
    cents = int(Decimal(value) * 100)
    if abs(cents) > MAX_CENTS:
        raise CsvFormatError(f"amount {raw!r} is larger than the database can store")
    return cents


@dataclass(frozen=True)
class Disagreement:
    """A matched row whose incoming description really differs from the stored one."""

    booked_on: date
    amount_cents: int
    line_no: int | None
    stored_description: str
    incoming_description: str


@dataclass(frozen=True)
class ImportSummary:
    """How many rows a file held, how many were new, and how matches compared."""

    rows_read: int
    inserted: int
    cosmetic: int = 0
    disagreements: tuple[Disagreement, ...] = ()


DedupKey = tuple[date, int | None, int, int]


@dataclass(frozen=True)
class ParsedRow:
    """One transaction parsed from a source, before it becomes a Transaction.

    `transacted_on` is None when the source gives only a booking date."""

    booked_on: date
    amount_cents: int
    balance_after_cents: int | None
    description: str
    raw_description: str
    balance_before_cents: int | None
    line_no: int | None
    occurrence: int = 0
    transacted_on: date | None = None
    card_identifier: str | None = None

    @property
    def dedup_key(self) -> DedupKey:
        """The account-scoped part of the dedup key."""
        return (self.booked_on, self.balance_after_cents, self.amount_cents, self.occurrence)


def find_card(raw_description: str, profile: ImportProfile) -> str | None:
    """Return the identifier of the card that paid, if the description names one."""
    if profile.card_pattern is None:
        return None
    found = profile.card_pattern.search(raw_description)
    return None if found is None else found.group(1)


def open_text(raw: bytes, profile: ImportProfile) -> io.TextIOWrapper:
    """Pick the first encoding that decodes all of `raw`, then stream it line by line."""
    encoding = "utf-8-sig"
    try:
        raw.decode(encoding)
    except UnicodeDecodeError:
        if profile.fallback_encoding is None:
            raise
        encoding = profile.fallback_encoding
        raw.decode(encoding)
    return io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, newline="")


def _bad_value(raw: str, kind: str, shape: re.Pattern[str], reason: str) -> str:
    """Describe an unreadable field without echoing it unless it looks like a plain `kind`."""
    value = raw.strip()
    if len(value) <= 16 and shape.fullmatch(value):
        return f"{value!r} {reason}"
    return f"<{len(raw)} characters, not {kind}>"


def _read_row(
    fields: list[str], lineno: int, profile: ImportProfile
) -> tuple[ParsedRow | None, str | None]:
    """Parse one split line; on failure return no row and `<column>: <message>`.

    The message is built from the column name and the profile's format, never from the parser's own
    text, which quotes the raw value."""
    column = "booked_on"
    try:
        booked_on = profile.parse_date(fields[profile.booked_on])
        column = "amount"
        amount = parse_cents(fields[profile.amount], profile)
        column = "balance_after"
        balance_after = (
            None
            if profile.balance_after is None
            else parse_cents(fields[profile.balance_after], profile)
        )
        column = "balance_before"
        balance_before = (
            None
            if profile.balance_before is None
            else parse_cents(fields[profile.balance_before], profile)
        )
    except (CsvFormatError, ValueError, InvalidOperation):
        if column == "booked_on":
            # Never quoted: an 8-digit account or KvK number shifted into this column looks
            # like a date.
            message = f"<{len(fields[profile.booked_on])} characters, not a date>"
        else:
            index = {
                "amount": profile.amount,
                "balance_after": profile.balance_after,
                "balance_before": profile.balance_before,
            }[column]
            assert index is not None
            message = _bad_value(
                fields[index],
                "an amount",
                profile.amount_pattern,
                f"is not an amount in {profile.name}'s format",
            )
        return None, f"{column}: {message}"
    description = fields[profile.description]
    return (
        ParsedRow(
            booked_on=booked_on,
            amount_cents=amount,
            balance_after_cents=balance_after,
            description=description,
            raw_description=description,
            balance_before_cents=balance_before,
            line_no=lineno,
            card_identifier=find_card(description, profile),
        ),
        None,
    )


def parse(lines: Iterable[str], profile: ImportProfile) -> Iterator[ParsedRow]:
    """Parse export lines into rows according to `profile`."""
    reader = csv.reader(lines, delimiter=profile.delimiter)

    indices = [profile.booked_on, profile.amount, profile.description]
    if profile.balance_before is not None:
        indices.append(profile.balance_before)
    if profile.balance_after is not None:
        indices.append(profile.balance_after)
    required = max(indices) + 1

    lineno = 0
    while True:
        lineno += 1
        try:
            fields = next(reader)
        except StopIteration:
            return
        except csv.Error:
            # Raised here, outside the handler, so the driver's text never travels with it.
            failed = True
        else:
            failed = False
        if failed:
            raise CsvFormatError(f"line {lineno}: the file is not valid CSV")
        if lineno == 1 and profile.has_header:
            continue
        if not fields:
            continue
        if len(fields) < required:
            raise CsvFormatError(
                f"line {lineno}: expected at least {required} columns, got {len(fields)}"
            )
        row, bad_column = _read_row(fields, lineno, profile)
        if row is None:
            assert bad_column is not None
            raise CsvFormatError(f"line {lineno}, {bad_column}")
        if (
            row.balance_before_cents is not None
            and row.balance_after_cents is not None
            and row.balance_before_cents + row.amount_cents != row.balance_after_cents
        ):
            raise CsvFormatError(
                f"line {lineno}: startsaldo {row.balance_before_cents} + amount "
                f"{row.amount_cents} != endsaldo {row.balance_after_cents}"
            )
        yield row


NORMALIZER_VERSION = 1
_SEPARATORS = str.maketrans(",:/", "   ")

NOISE_WORDS = frozenset(
    {
        # transaction type
        "bea",
        "sepa",
        "trtp",
        "incasso",
        "algemeen",
        "doorlopend",
        "overboeking",
        "ideal",
        "wero",
        # sepa field labels
        "naam",
        "omschrijving",
        "iban",
        "bic",
        "kenmerk",
        "machtiging",
        "incassant",
        "land",
        "nr",
        # placeholders
        "notprovided",
        # legal form
        "b.v.",
        "bv",
        "nv",
    }
)

_LONG_DIGIT_RUN = re.compile(r"\d{4,}")


def _is_noise(token: str) -> bool:
    """True for noise words, letterless tokens, and long digit runs."""
    return (
        token in NOISE_WORDS
        or not any(char.isalpha() for char in token)
        or _LONG_DIGIT_RUN.search(token) is not None
    )


def normalize_text(text: str) -> str:
    """Casefold, compose to NFC, split on , : / then drop noise tokens."""
    folded = unicodedata.normalize("NFC", text.casefold()).translate(_SEPARATORS)
    return " ".join(token for token in folded.split() if not _is_noise(token))


class MatchKind(StrEnum):
    """How an incoming row's description compares with the stored row it matched."""

    EXACT = "exact"
    COSMETIC = "cosmetic"
    REAL = "real"


def match_kind(stored_raw: str, incoming_raw: str) -> MatchKind:
    """Compare raw texts, then both re-normalized with today's rules; empty agrees with nothing."""
    if stored_raw == incoming_raw:
        return MatchKind.EXACT
    normalized = normalize_text(stored_raw)
    if normalized and normalized == normalize_text(incoming_raw):
        return MatchKind.COSMETIC
    return MatchKind.REAL


def normalize(rows: Iterator[ParsedRow]) -> Iterator[ParsedRow]:
    """Normalize each row's description from its raw text."""
    for row in rows:
        yield replace(row, description=normalize_text(row.raw_description))


def assign_occurrences(rows: Iterator[ParsedRow]) -> Iterator[ParsedRow]:
    """Number rows sharing date, balance and amount, 0-based in file order."""
    counts: Counter[tuple[date, int | None, int]] = Counter()
    for row in rows:
        same = (row.booked_on, row.balance_after_cents, row.amount_cents)
        yield replace(row, occurrence=counts[same])
        counts[same] += 1


def dedup(rows: Iterator[ParsedRow], existing: Iterable[DedupKey]) -> Iterator[ParsedRow]:
    """Drop rows already stored, and duplicates within this file."""
    seen = set(existing)
    for row in rows:
        if row.dedup_key in seen:
            continue
        seen.add(row.dedup_key)
        yield row


async def stored_descriptions(
    session: AsyncSession, account_id: int, keys: list[DedupKey]
) -> dict[DedupKey, str]:
    """Return the stored raw description for each of `keys` already in this account."""
    columns = (
        Transaction.booked_on,
        Transaction.balance_after_cents,
        Transaction.amount_cents,
        Transaction.occurrence,
    )
    stmt = select(*columns, Transaction.raw_description).where(
        Transaction.account_id == account_id,
        tuple_(*columns).in_(keys),
    )
    result = await session.execute(stmt)
    return {
        (booked, balance, amount, occ): raw for booked, balance, amount, occ, raw in result.all()
    }


async def import_rows(
    session: AsyncSession,
    account: Account,
    lines: Iterable[str],
    import_batch_id: int,
    batch_size: int = 500,
) -> ImportSummary:
    """Import one account's CSV export lines, parsed with the account's bank profile."""
    profile = PROFILES[BankName(account.bank_name)]

    if profile.balance_after is None:
        raise UnsupportedProfile(
            f"{profile.name} exports no running balance; dedup Path 2 "
            "(content hash + occurrence) is designed but not built."
        )

    return await import_parsed(session, account, parse(lines, profile), import_batch_id, batch_size)


async def import_parsed(
    session: AsyncSession,
    account: Account,
    rows: Iterator[ParsedRow],
    import_batch_id: int,
    batch_size: int = 500,
) -> ImportSummary:
    """Normalize, dedup and persist parsed rows from any source. No rows is not an error.

    A row naming a card the account has links to it; an unknown card's
    identifier is stored so the row can be linked when the card is added."""
    cards: dict[str, int] = {
        identifier: card_id
        for identifier, card_id in await session.execute(
            select(Card.identifier, Card.id).where(Card.account_id == account.id)
        )
    }

    rows_read = 0
    inserted = 0
    cosmetic = 0
    disagreements: list[Disagreement] = []
    for chunk in batched(assign_occurrences(normalize(rows)), batch_size, strict=False):
        rows_read += len(chunk)
        stored = await stored_descriptions(session, account.id, [row.dedup_key for row in chunk])
        for row in chunk:
            stored_raw = stored.get(row.dedup_key)
            if stored_raw is None:
                continue
            kind = match_kind(stored_raw, row.raw_description)
            if kind is MatchKind.COSMETIC:
                cosmetic += 1
            elif kind is MatchKind.REAL:
                disagreements.append(
                    Disagreement(
                        booked_on=row.booked_on,
                        amount_cents=row.amount_cents,
                        line_no=row.line_no,
                        stored_description=stored_raw,
                        incoming_description=row.raw_description,
                    )
                )
        fresh = [
            Transaction(
                account_id=account.id,
                booked_on=row.booked_on,
                transacted_on=row.transacted_on or row.booked_on,
                card_identifier=row.card_identifier,
                card_id=None if row.card_identifier is None else cards.get(row.card_identifier),
                amount_cents=row.amount_cents,
                balance_before_cents=row.balance_before_cents,
                balance_after_cents=row.balance_after_cents,
                description=row.description,
                raw_description=row.raw_description,
                line_no=row.line_no,
                occurrence=row.occurrence,
                normalizer_version=NORMALIZER_VERSION,
                import_batch_id=import_batch_id,
            )
            for row in dedup(iter(chunk), stored.keys())
        ]
        session.add_all(fresh)
        await session.flush()
        # Every row starts as one uncategorized split of its whole amount; the rules run next.
        session.add_all(
            TransactionSplit(transaction_id=row.id, amount_cents=row.amount_cents) for row in fresh
        )
        inserted += len(fresh)
        await session.flush()

    return ImportSummary(
        rows_read=rows_read,
        inserted=inserted,
        cosmetic=cosmetic,
        disagreements=tuple(disagreements),
    )
