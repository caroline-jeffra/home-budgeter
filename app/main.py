"""FastAPI application and route definitions."""

from collections.abc import Sequence
from datetime import date
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Path,
    Query,
    UploadFile,
    status,
)
from fastapi.requests import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import CursorResult, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_auth
from app.budget import (
    activate_period,
    get_period,
    has_split_in,
    in_month,
    is_uncategorized,
    period_status,
    prefill_allocations,
    read_period,
    remove_allocation,
    require_non_negative,
    require_open,
    set_allocation,
)
from app.categories import read_for_use, require_active
from app.continuity import chain_breaks
from app.db import LOCK_CONFLICT_DETAIL, RETRYABLE_LOCK_ERRORS, get_session
from app.idempotency import KeyReusedError, claim, record, request_hash
from app.importer import ImportRejected, check_upload
from app.ingest import NORMALIZER_VERSION, PROFILES, normalize_text
from app.jobs import enqueue_import
from app.matches import create_match, delete_match, read_match
from app.models import (
    Account,
    BankName,
    BudgetAllocation,
    BudgetPeriod,
    Card,
    CategorizedBy,
    Category,
    CategoryRule,
    HouseholdMember,
    ImportJob,
    ImportJobStatus,
    PeriodState,
    Transaction,
    TransactionSplit,
    TransferMatch,
    TransferMatchRow,
)
from app.rules import apply_rules, apply_rules_by_rule, learn_rule, precedence
from app.schemas import (
    MAX_ID,
    PERIOD_PATTERN,
    AccountCreate,
    AccountRead,
    AllocationRead,
    AllocationSet,
    BudgetPeriodActivated,
    BudgetPeriodCreate,
    BudgetPeriodDetail,
    BudgetPeriodRead,
    BudgetPeriodUpdate,
    BudgetStatus,
    BulkCategorize,
    BulkCategorized,
    CardCreate,
    CardCreated,
    CardRead,
    CategoryCreate,
    CategoryRead,
    CategoryRuleCreate,
    CategoryRuleRead,
    CategoryUpdate,
    HouseholdMemberCreate,
    HouseholdMemberRead,
    ImportJobRead,
    ImportResult,
    ReconciliationRead,
    RulesApplied,
    SplitCreate,
    SplitUpdate,
    TransactionCategorize,
    TransactionCategorized,
    TransactionCreate,
    TransactionRead,
    TransactionSplitsRead,
    TransferMatchCreate,
    TransferMatchRead,
)
from app.splits import (
    decided_by_hand,
    derive_category,
    find_split,
    give_to_remainder,
    lock_transaction,
    read_all,
    read_splits,
    require_remainder,
    require_row_sign,
    require_unmatched,
    take_from_remainder,
)

app = FastAPI(title="Home Budgeter")

router = APIRouter(dependencies=[Depends(require_auth)])

app.include_router(router)

Session = Annotated[AsyncSession, Depends(get_session)]
PeriodPath = Annotated[str, Path(pattern=PERIOD_PATTERN)]
IdPath = Annotated[int, Path(ge=1, le=MAX_ID)]


@app.exception_handler(OperationalError)
async def lock_timeout_is_a_conflict(request: Request, exc: OperationalError) -> JSONResponse:
    """A lock wait cut short, or lost to a deadlock, means another request holds the row: 409."""
    if getattr(exc.orig, "sqlstate", None) not in RETRYABLE_LOCK_ERRORS:
        raise exc
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"detail": LOCK_CONFLICT_DETAIL},
    )


MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# SQLSTATEs `create_transaction` answers for; anything else is not the caller's doing.
FOREIGN_KEY_VIOLATION = "23503"
UNIQUE_VIOLATION = "23505"


@app.get("/health")
async def health_check(session: Annotated[AsyncSession, Depends(get_session)]) -> dict[str, str]:
    """Simple round trip execution to supply database connection health check."""
    await session.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.post("/accounts", response_model=AccountRead, status_code=201)
async def create_account(payload: AccountCreate, session: Session) -> Account:
    """Creates an account with unique name and unique IBAN. Duplicates are a 409."""
    account = Account(**payload.model_dump())
    session.add(account)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account name or IBAN already exists.",
        ) from exc
    await session.refresh(account)
    return account


@router.get("/accounts", response_model=list[AccountRead])
async def list_accounts(session: Session) -> Sequence[Account]:
    """Lists all accounts, oldest first."""
    result = await session.scalars(select(Account).order_by(Account.id))
    return result.all()


async def _read_bounded(file: UploadFile, limit: int | None = None) -> bytes:
    """Reads an upload in chunks, rejecting anything past `limit`."""
    limit = limit or MAX_UPLOAD_BYTES
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(64 * 1024):
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"File exceeds the {limit} byte limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


IMPORT_ACCEPTED = {
    "model": ImportJobRead,
    "description": "The file is queued for a background import. Poll the job in `Location`.",
    "headers": {
        "Location": {
            "description": "The import job to poll, as a relative path: `/import-jobs/{id}`.",
            "schema": {"type": "string"},
        }
    },
}


def _rejected(exc: ImportRejected) -> HTTPException:
    """The HTTP error for a rejection, with the same status and detail the import would store."""
    detail = exc.detail if isinstance(exc.detail, str) else exc.detail.model_dump(mode="json")
    return HTTPException(status_code=exc.status, detail=detail)


@router.post(
    "/accounts/{account_id}/import",
    response_model=ImportResult,
    status_code=status.HTTP_200_OK,
    responses={status.HTTP_202_ACCEPTED: IMPORT_ACCEPTED},
)
async def import_transactions(
    account_id: IdPath,
    session: Session,
    file: Annotated[UploadFile, File()],
) -> ImportResult | JSONResponse:
    """Accepts a bank CSV for one account and queues its import in the background.

    A new file is answered 202 with the import job and a `Location` to poll; the same file
    already queued or running returns that job. A file already imported is answered 200
    with its stored batch at once, and a voided file is a 409."""
    account = await session.get(Account, account_id)
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No account with id {account_id}",
        )

    bank = BankName(account.bank_name)
    if bank not in PROFILES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"{bank.value} accounts have no CSV import; they import from statements",
        )

    raw = await _read_bounded(file)
    filename = file.filename or ""
    # A job that finishes between the check and the insert sends the upload back to the
    # check once: its stored batch answers, or the file is queued again.
    for _ in range(2):
        try:
            stored = await check_upload(session, account, raw)
        except ImportRejected as exc:
            raise _rejected(exc) from exc
        if stored is not None:
            return stored
        job = await enqueue_import(session, account.id, filename, raw)
        if job is not None:
            await session.commit()
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content=ImportJobRead.model_validate(job).model_dump(mode="json"),
                headers={"Location": f"/import-jobs/{job.id}"},
            )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="This file's import changed while it was being queued; retry the upload.",
    )


@router.get("/import-jobs/{job_id}", response_model=ImportJobRead)
async def read_import_job(job_id: IdPath, session: Session) -> ImportJob:
    """Reads one import job: its status, and its result or error once it has finished."""
    job = await session.get(ImportJob, job_id)
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No import job with id {job_id}",
        )
    return job


@router.get("/import-jobs", response_model=list[ImportJobRead])
async def list_import_jobs(
    session: Session,
    job_status: Annotated[ImportJobStatus | None, Query(alias="status")] = None,
    account_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> Sequence[ImportJob]:
    """Lists import jobs newest-first, capped at `limit`, never loading file bytes."""
    query = select(ImportJob)
    if job_status is not None:
        query = query.where(ImportJob.status == job_status)
    if account_id is not None:
        query = query.where(ImportJob.account_id == account_id)
    result = await session.scalars(query.order_by(ImportJob.id.desc()).limit(limit))
    return result.all()


@router.get("/accounts/{account_id}/reconciliation", response_model=ReconciliationRead)
async def reconcile_account(account_id: IdPath, session: Session) -> ReconciliationRead:
    """Every gap in an account's balance chain; conflicts are never stored."""
    if await session.get(Account, account_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No account with id {account_id}",
        )
    gaps = await chain_breaks(session, account_id)
    return ReconciliationRead(account_id=account_id, continuous=not gaps, gaps=gaps)


@router.post("/categories", response_model=CategoryRead, status_code=201)
async def create_category(payload: CategoryCreate, session: Session) -> Category:
    """Creates a category. The name is unique; a duplicate is a 409."""
    category = Category(**payload.model_dump())
    session.add(category)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Category name already exists",
        ) from exc
    await session.refresh(category)
    return category


@router.patch("/categories/{category_id}", response_model=CategoryRead)
async def update_category(
    category_id: IdPath, payload: CategoryUpdate, session: Session
) -> Category:
    """Renames a category, changes `is_recurring` and deactivates or reactivates it.

    The category row is locked, then every field applies in one commit or none. Deactivating
    again keeps the first timestamp; a name another category holds, deactivated or not, is a 409."""
    category = await session.scalar(
        select(Category)
        .where(Category.id == category_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No category with id {category_id}"
        )
    if payload.name is not None and payload.name != category.name:
        taken = await session.scalar(
            select(Category.id).where(Category.name == payload.name, Category.id != category.id)
        )
        if taken is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Category name already exists"
            )
        category.name = payload.name
    if payload.is_recurring is not None:
        category.is_recurring = payload.is_recurring
    if payload.archived is False:
        category.archived_at = None
    elif payload.archived and category.archived_at is None:
        category.archived_at = func.now()
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Category name already exists"
        ) from exc
    await session.refresh(category)
    return category


@router.delete(
    "/categories/{category_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={
        status.HTTP_204_NO_CONTENT: {"description": "Nothing pointed at it; deleted"},
        status.HTTP_200_OK: {"model": CategoryRead, "description": "In use; deactivated"},
    },
)
async def delete_category(category_id: IdPath, session: Session) -> Response:
    """Deletes a category nothing points at; one in use is deactivated and returned instead.

    The row is locked first, so no new reference can appear between the check and the write."""
    category = await session.scalar(
        select(Category)
        .where(Category.id == category_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No category with id {category_id}"
        )
    in_use = await session.scalar(
        select(
            or_(
                select(Transaction.id).where(Transaction.category_id == category.id).exists(),
                select(TransactionSplit.id)
                .where(TransactionSplit.category_id == category.id)
                .exists(),
                select(CategoryRule.id).where(CategoryRule.category_id == category.id).exists(),
                select(BudgetAllocation.id)
                .where(BudgetAllocation.category_id == category.id)
                .exists(),
                select(Category.id).where(Category.parent_id == category.id).exists(),
            )
        )
    )
    if not in_use:
        await session.delete(category)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Category came into use while it was being deleted; retry",
            ) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if category.archived_at is None:
        category.archived_at = func.now()
    await session.commit()
    await session.refresh(category)
    return JSONResponse(content=CategoryRead.model_validate(category).model_dump(mode="json"))


@router.get("/categories", response_model=list[CategoryRead])
async def list_categories(session: Session, include_archived: bool = False) -> Sequence[Category]:
    """Lists active categories alphabetically; `include_archived` adds the deactivated ones."""
    query = select(Category).order_by(Category.name)
    if not include_archived:
        query = query.where(Category.archived_at.is_(None))
    result = await session.scalars(query)
    return result.all()


def _rule_read(rule: CategoryRule, *, active: bool) -> CategoryRuleRead:
    """A rule with whether its category is active, which is not a column of the rule."""
    return CategoryRuleRead(
        id=rule.id,
        category_id=rule.category_id,
        match_token=rule.match_token,
        match_type=rule.match_type,
        times_applied=rule.times_applied,
        source_transaction_id=rule.source_transaction_id,
        active=active,
    )


@router.post("/category-rules", response_model=CategoryRuleRead, status_code=201)
async def create_category_rule(payload: CategoryRuleCreate, session: Session) -> CategoryRuleRead:
    """Creates a rule on the normalized form of `match_token`; a duplicate is a 409."""
    token = normalize_text(payload.match_token)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="match_token has no words left once normalized",
        )
    category = await read_for_use(session, payload.category_id)
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No category with id {payload.category_id}",
        )
    require_active(category)
    rule = CategoryRule(
        category_id=payload.category_id,
        match_token=token,
        match_type=payload.match_type,
        normalizer_version=NORMALIZER_VERSION,
    )
    session.add(rule)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A {payload.match_type.value} rule for {token!r} already exists",
        ) from exc
    await session.refresh(rule)
    return _rule_read(rule, active=True)


@router.get("/category-rules", response_model=list[CategoryRuleRead])
async def list_category_rules(session: Session) -> list[CategoryRuleRead]:
    """Lists all rules in the order they are tried, strongest first.

    `active` is false for a rule whose category is deactivated; it is read from a join, so
    it is never stale."""
    rows = (
        await session.execute(
            select(CategoryRule, Category.archived_at.is_(None))
            .join(Category, Category.id == CategoryRule.category_id)
            .execution_options(populate_existing=True)
        )
    ).all()
    return [
        _rule_read(rule, active=active)
        for rule, active in sorted(rows, key=lambda row: precedence(row[0]))
    ]


@router.delete("/category-rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_category_rule(rule_id: IdPath, session: Session) -> Response:
    """Deletes a rule. Transactions it already categorized keep their category."""
    rule = await session.get(CategoryRule, rule_id)
    if rule is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No rule with id {rule_id}"
        )
    await session.delete(rule)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/category-rules/apply", response_model=RulesApplied)
async def apply_category_rules(session: Session) -> RulesApplied:
    """Runs every rule over the uncategorized transactions."""
    categorized = await apply_rules(session)
    await session.commit()
    return RulesApplied(categorized=categorized)


@router.post("/household-members", response_model=HouseholdMemberRead, status_code=201)
async def create_household_member(
    payload: HouseholdMemberCreate, session: Session
) -> HouseholdMember:
    """Creates a household member. The name is unique; a duplicate is a 409."""
    member = HouseholdMember(**payload.model_dump())
    session.add(member)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Household member name already exists",
        ) from exc
    await session.refresh(member)
    return member


@router.get("/household-members", response_model=list[HouseholdMemberRead])
async def list_household_members(session: Session) -> Sequence[HouseholdMember]:
    """Lists all household members, alphabetically."""
    result = await session.scalars(select(HouseholdMember).order_by(HouseholdMember.name))
    return result.all()


@router.post("/accounts/{account_id}/cards", response_model=CardCreated, status_code=201)
async def create_card(account_id: IdPath, payload: CardCreate, session: Session) -> CardCreated:
    """Adds a card to an account and links the rows already imported with its identifier."""
    if await session.get(Account, account_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No account with id {account_id}"
        )
    if await session.get(HouseholdMember, payload.household_member_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No household member with id {payload.household_member_id}",
        )

    card = Card(account_id=account_id, **payload.model_dump())
    session.add(card)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Account {account_id} already has a card {payload.identifier}",
        ) from exc
    linked: CursorResult[tuple[()]] = await session.execute(  # type: ignore[assignment]
        update(Transaction)
        .where(
            Transaction.account_id == account_id,
            Transaction.card_identifier == card.identifier,
            Transaction.card_id.is_(None),
        )
        .values(card_id=card.id)
    )
    created = CardCreated(
        id=card.id,
        account_id=card.account_id,
        household_member_id=card.household_member_id,
        identifier=card.identifier,
        linked_transactions=linked.rowcount,
    )
    await session.commit()
    return created


@router.get("/accounts/{account_id}/cards", response_model=list[CardRead])
async def list_cards(account_id: IdPath, session: Session) -> Sequence[Card]:
    """Lists an account's cards by identifier. An unknown account is a 404."""
    if await session.get(Account, account_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"No account with id {account_id}"
        )
    result = await session.scalars(
        select(Card).where(Card.account_id == account_id).order_by(Card.identifier)
    )
    return result.all()


TRANSACTION_CREATE_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_400_BAD_REQUEST: {"description": "Unknown account_id or category_id"},
    status.HTTP_409_CONFLICT: {
        "description": "The transaction already exists, the category is deactivated, or "
        "another request holds the row"
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": "Invalid body, or an Idempotency-Key already used with another request"
    },
}


@router.post(
    "/transactions",
    response_model=TransactionRead,
    status_code=201,
    responses=TRANSACTION_CREATE_ERRORS,
)
async def create_transaction(
    payload: TransactionCreate,
    session: Session,
    idempotency_key: Annotated[str | None, Header(min_length=1, max_length=255)] = None,
) -> TransactionRead | JSONResponse:
    """Creates a transaction and its full-amount split; a repeated Idempotency-Key replays."""
    if idempotency_key is not None:
        try:
            saved = await claim(session, idempotency_key, request_hash(payload))
        except KeyReusedError as exc:
            await session.rollback()
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Idempotency-Key was already used with a different request",
            ) from exc
        if saved is not None:
            await session.rollback()
            return JSONResponse(status_code=saved.status_code, content=saved.body)

    if payload.category_id is not None:
        category = await read_for_use(session, payload.category_id)
        if category is not None:
            try:
                require_active(category)
            except HTTPException:
                # Release the idempotency key claim so the same key can succeed after reactivation.
                await session.rollback()
                raise

    transaction = Transaction(
        **payload.model_dump(exclude={"description"}),
        description=normalize_text(payload.description),
        raw_description=payload.description,
        normalizer_version=NORMALIZER_VERSION,
        categorized_by=None if payload.category_id is None else CategorizedBy.MANUAL,
    )
    session.add(transaction)
    try:
        await session.flush()

        session.add(
            TransactionSplit(
                transaction_id=transaction.id,
                category_id=transaction.category_id,
                amount_cents=transaction.amount_cents,
            )
        )
        created = TransactionRead.model_validate(transaction)
        if idempotency_key is not None:
            await record(
                session, idempotency_key, status.HTTP_201_CREATED, created.model_dump(mode="json")
            )

        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        # Only an unknown id or a repeated row is the caller's doing: any other constraint,
        # such as the one that keeps the splits adding up, is a bug and stays a 500.
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate == FOREIGN_KEY_VIOLATION:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Unknown account_id or category_id",
            ) from exc
        if sqlstate == UNIQUE_VIOLATION:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A transaction with this account, date, balance, amount and occurrence "
                "already exists",
            ) from exc
        raise
    return created


@router.patch("/transactions/{transaction_id}/category", response_model=TransactionCategorized)
async def categorize_transaction(
    transaction_id: IdPath, payload: TransactionCategorize, session: Session
) -> TransactionCategorized:
    """Sets or clears a transaction's category by hand, optionally teaching an exact rule.

    The row is categorized first, so no rule can claim it, then the rule is saved
    and applied to the other uncategorized rows, all in one commit. The row is locked, so
    its category and its split cannot be pulled apart by a concurrent request."""
    transaction = await session.scalar(
        select(Transaction)
        .where(Transaction.id == transaction_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No transaction with id {transaction_id}",
        )
    if payload.category_id is not None:
        category = await read_for_use(session, payload.category_id)
        if category is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No category with id {payload.category_id}",
            )
        require_active(category)
    splits = (
        await session.scalars(
            select(TransactionSplit).where(TransactionSplit.transaction_id == transaction.id)
        )
    ).all()
    if len(splits) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This transaction is split across categories; edit its splits instead",
        )
    await require_unmatched(session, transaction.id)

    transaction.category_id = payload.category_id
    # A cleared row stays marked as decided by hand, so the rules leave it uncategorized.
    transaction.categorized_by = CategorizedBy.MANUAL
    for split in splits:
        split.category_id = payload.category_id
    await session.flush()

    rule_id = None
    also_categorized = 0
    if payload.learn:
        rule_id = await learn_rule(session, transaction)
        if rule_id is not None:
            applied = await apply_rules_by_rule(session)
            also_categorized = applied[rule_id]
    await session.commit()
    await session.refresh(transaction)
    return TransactionCategorized(
        **TransactionRead.model_validate(transaction).model_dump(),
        rule_id=rule_id,
        also_categorized=also_categorized,
    )


@router.post("/transactions/categorize", response_model=BulkCategorized)
async def categorize_transactions(payload: BulkCategorize, session: Session) -> BulkCategorized:
    """Sets or clears one category on many transactions, all or nothing.

    Checks run in this order: unknown category 404, unknown transactions 404, deactivated
    category 409, split transactions 409, matched transactions 409; the detail lists the ids
    at fault. The rows are
    locked in id order, changed together, then an exact rule is learned per distinct
    description in sorted order and the rules run once, all in one commit."""
    category = None
    if payload.category_id is not None:
        category = await read_for_use(session, payload.category_id)
        if category is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No category with id {payload.category_id}",
            )
    rows = (
        await session.scalars(
            select(Transaction)
            .where(Transaction.id.in_(payload.transaction_ids))
            .order_by(Transaction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    unknown = sorted(set(payload.transaction_ids) - {row.id for row in rows})
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No transactions with ids {', '.join(map(str, unknown))}",
        )
    if category is not None:
        require_active(category)
    split_up = sorted(
        (
            await session.scalars(
                select(TransactionSplit.transaction_id)
                .where(TransactionSplit.transaction_id.in_(payload.transaction_ids))
                .group_by(TransactionSplit.transaction_id)
                .having(func.count() > 1)
            )
        ).all()
    )
    if split_up:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Transactions {', '.join(map(str, split_up))} are split across categories; "
                "edit their splits instead"
            ),
        )
    matched = sorted(
        (
            await session.scalars(
                select(TransferMatchRow.transaction_id).where(
                    TransferMatchRow.transaction_id.in_(payload.transaction_ids)
                )
            )
        ).all()
    )
    if matched:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Transactions {', '.join(map(str, matched))} are owned by a transfer match; "
                "unmatch them first"
            ),
        )

    for row in rows:
        row.category_id = payload.category_id
        row.categorized_by = CategorizedBy.MANUAL
    await session.execute(
        update(TransactionSplit)
        .where(TransactionSplit.transaction_id.in_(payload.transaction_ids))
        .values(category_id=payload.category_id)
        .execution_options(synchronize_session=False)
    )
    await session.flush()

    rule_ids: list[int] = []
    also_categorized = 0
    if payload.learn and payload.category_id is not None:
        by_description: dict[str, Transaction] = {}
        for row in rows:
            if row.description:
                by_description.setdefault(row.description, row)
        for description in sorted(by_description):
            rule_id = await learn_rule(session, by_description[description])
            if rule_id is not None:
                rule_ids.append(rule_id)
        if rule_ids:
            applied = await apply_rules_by_rule(session)
            also_categorized = sum(applied[rule_id] for rule_id in rule_ids)
    await session.commit()
    return BulkCategorized(
        categorized=len(rows), rule_ids=rule_ids, also_categorized=also_categorized
    )


SPLIT_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "Unknown transaction, split or category"},
    status.HTTP_409_CONFLICT: {
        "description": "Deactivated category, a transfer match owns the splits, or the "
        "split cannot be deleted"
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": "Zero or wrongly signed amount, or the remainder cannot cover it"
    },
}


@router.get(
    "/transactions/{transaction_id}/splits",
    response_model=TransactionSplitsRead,
    responses={status.HTTP_404_NOT_FOUND: SPLIT_ERRORS[status.HTTP_404_NOT_FOUND]},
)
async def get_splits(transaction_id: IdPath, session: Session) -> TransactionSplitsRead:
    """Reads a transaction with its splits; the one with no category is the remainder."""
    transaction = await session.scalar(select(Transaction).where(Transaction.id == transaction_id))
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No transaction with id {transaction_id}",
        )
    return await read_all(session, transaction)


@router.post(
    "/transactions/{transaction_id}/splits",
    response_model=TransactionSplitsRead,
    status_code=status.HTTP_201_CREATED,
    responses=SPLIT_ERRORS,
)
async def carve_split(
    transaction_id: IdPath, payload: SplitCreate, session: Session
) -> TransactionSplitsRead:
    """Carves a categorized split out of the remainder.

    A row with no remainder is a 422: an uncategorized import is one remainder and carves at
    once, while a categorized row is split by lowering its split first. Checks run in this
    order: unknown transaction 404, unknown category 404, deactivated category 409, a row
    owned by a transfer match 409, then the amount 422."""
    transaction = await lock_transaction(session, transaction_id)
    category = await read_for_use(session, payload.category_id)
    if category is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No category with id {payload.category_id}",
        )
    require_active(category)
    await require_unmatched(session, transaction.id)
    require_row_sign(transaction, payload.amount_cents)
    splits = await read_splits(session, transaction.id)
    require_remainder(splits)
    await take_from_remainder(session, splits, payload.amount_cents)
    session.add(
        TransactionSplit(
            transaction_id=transaction.id,
            category_id=category.id,
            amount_cents=payload.amount_cents,
        )
    )
    await session.flush()
    splits = await read_splits(session, transaction.id)
    derive_category(transaction, splits)
    decided_by_hand(transaction)
    await session.flush()
    answer = await read_all(session, transaction)
    await session.commit()
    return answer


@router.patch(
    "/transactions/{transaction_id}/splits/{split_id}",
    response_model=TransactionSplitsRead,
    responses=SPLIT_ERRORS,
)
async def edit_split(
    transaction_id: IdPath, split_id: IdPath, payload: SplitUpdate, session: Session
) -> TransactionSplitsRead:
    """Changes a split's amount or category.

    Lowering a split moves the difference to the remainder, creating it; raising one eats the
    remainder, else a 422 names the shortfall. The remainder's amount cannot be edited, but
    giving it a category makes it an ordinary split. Checks run in this order: unknown
    transaction 404, unknown split 404 (a split of another row too), unknown category 404,
    deactivated category 409, a row owned by a transfer match 409, then the amounts 422."""
    transaction = await lock_transaction(session, transaction_id)
    splits = await read_splits(session, transaction.id)
    split = find_split(splits, transaction.id, split_id)
    if payload.category_id is not None:
        category = await read_for_use(session, payload.category_id)
        if category is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No category with id {payload.category_id}",
            )
        require_active(category)
    await require_unmatched(session, transaction.id)
    if payload.amount_cents is not None:
        if split.category_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The remainder's amount cannot be edited; carve or edit the other splits",
            )
        require_row_sign(transaction, payload.amount_cents)
        change = payload.amount_cents - split.amount_cents
        if abs(payload.amount_cents) < abs(split.amount_cents):
            await give_to_remainder(session, transaction, splits, -change)
        elif change != 0:
            await take_from_remainder(session, splits, change)
        split.amount_cents = payload.amount_cents
    if payload.category_id is not None:
        split.category_id = payload.category_id
    await session.flush()
    derive_category(transaction, await read_splits(session, transaction.id))
    decided_by_hand(transaction)
    await session.flush()
    answer = await read_all(session, transaction)
    await session.commit()
    return answer


@router.delete(
    "/transactions/{transaction_id}/splits/{split_id}",
    response_model=TransactionSplitsRead,
    responses=SPLIT_ERRORS,
)
async def delete_split(
    transaction_id: IdPath, split_id: IdPath, session: Session
) -> TransactionSplitsRead:
    """Deletes a split, moving its amount to the remainder, creating it if need be.

    Deleting the remainder, or a transaction's only split, is a 409. Checks run in this
    order: unknown transaction 404, unknown split 404, a row owned by a transfer match 409."""
    transaction = await lock_transaction(session, transaction_id)
    splits = await read_splits(session, transaction.id)
    split = find_split(splits, transaction.id, split_id)
    await require_unmatched(session, transaction.id)
    if split.category_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="The remainder cannot be deleted"
        )
    if len(splits) == 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A transaction's only split cannot be deleted",
        )
    amount = split.amount_cents
    splits.remove(split)
    await session.delete(split)
    await session.flush()
    await give_to_remainder(session, transaction, splits, amount)
    derive_category(transaction, await read_splits(session, transaction.id))
    decided_by_hand(transaction)
    await session.flush()
    answer = await read_all(session, transaction)
    await session.commit()
    return answer


MATCH_ERRORS: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {"description": "Unknown transaction, match or gap category"},
    status.HTTP_409_CONFLICT: {
        "description": "A row is already matched or split, or the gap category is deactivated"
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": "Same account, wrong signs, or a gap category missing, needless or "
        "of the transfer kind"
    },
}


@router.post(
    "/transfer-matches",
    response_model=TransferMatchRead,
    status_code=status.HTTP_201_CREATED,
    responses={
        **MATCH_ERRORS,
        status.HTTP_201_CREATED: {
            "description": "Matched; `Location` is the match, as `/transfer-matches/{id}`",
            "headers": {"Location": {"schema": {"type": "string"}}},
        },
    },
)
async def match_transfer(
    payload: TransferMatchCreate, response: Response, session: Session
) -> TransferMatchRead:
    """Matches an outflow and an inflow in different accounts as one transfer.

    Equal amounts leave both rows out of the budget. When they differ, the gap becomes a split
    in `gap_category_id` on the larger-magnitude row and counts in the budget. A row can be in
    one match only, and a split row cannot be matched. While matched, a row's splits cannot be
    written."""
    match = await create_match(session, payload)
    answer = await read_match(session, match)
    await session.commit()
    response.headers["Location"] = f"/transfer-matches/{answer.id}"
    return answer


@router.get("/transfer-matches", response_model=list[TransferMatchRead])
async def list_transfer_matches(
    session: Session,
    transaction_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    account_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[TransferMatchRead]:
    """Lists matches, oldest first, capped at `limit`.

    `transaction_id` keeps the match a row is on; `account_id` the matches with a row in it."""
    query = select(TransferMatch)
    if transaction_id is not None:
        query = query.where(
            or_(
                TransferMatch.source_id == transaction_id,
                TransferMatch.destination_id == transaction_id,
            )
        )
    if account_id is not None:
        query = query.where(
            select(TransferMatchRow.transaction_id)
            .join(Transaction, Transaction.id == TransferMatchRow.transaction_id)
            .where(
                TransferMatchRow.match_id == TransferMatch.id, Transaction.account_id == account_id
            )
            .exists()
        )
    matches = (await session.scalars(query.order_by(TransferMatch.id).limit(limit))).all()
    return [await read_match(session, match) for match in matches]


@router.delete(
    "/transfer-matches/{match_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    responses={status.HTTP_404_NOT_FOUND: MATCH_ERRORS[status.HTTP_404_NOT_FOUND]},
)
async def unmatch_transfer(match_id: IdPath, session: Session) -> Response:
    """Unmatches a transfer, removing its gap split and restoring both rows' single split."""
    await delete_match(session, match_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/transactions", response_model=list[TransactionRead])
async def list_transactions(
    session: Session,
    account_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    date_from: date | None = None,
    date_to: date | None = None,
    category_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None,
    uncategorized: bool = False,
    period: Annotated[str | None, Query(pattern=PERIOD_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> Sequence[Transaction]:
    """Lists transactions newest-first, capped at `limit`.

    `period` keeps rows transacted in that month and `uncategorized` the rows the month's
    status counts as uncategorized; `category_id` cannot be combined with `uncategorized`."""
    if category_id is not None and uncategorized:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="category_id and uncategorized cannot be combined",
        )
    query = select(Transaction)
    if category_id is not None:
        query = query.where(has_split_in(category_id))
    if uncategorized:
        query = query.where(is_uncategorized())
    if period is not None:
        query = query.where(in_month(period))
    if account_id is not None:
        query = query.where(Transaction.account_id == account_id)
    if date_from is not None:
        query = query.where(Transaction.booked_on >= date_from)
    if date_to is not None:
        query = query.where(Transaction.booked_on <= date_to)

    query = query.order_by(Transaction.booked_on.desc(), Transaction.id.desc()).limit(limit)
    result = await session.scalars(query)
    return result.all()


@router.post("/budget-periods", response_model=BudgetPeriodDetail, status_code=201)
async def create_budget_period(payload: BudgetPeriodCreate, session: Session) -> BudgetPeriodDetail:
    """Creates a planned budget period, pre-filled from the last month that had allocations.

    A duplicate period is a 409, a negative income a 422."""
    duplicate = await session.scalar(
        select(BudgetPeriod.id).where(BudgetPeriod.period == payload.period)
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Budget period {payload.period} already exists",
        )
    require_non_negative(payload.expected_income_cents)
    period = BudgetPeriod(
        period=payload.period,
        expected_income_cents=payload.expected_income_cents,
        state=PeriodState.PLANNED,
    )
    session.add(period)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Budget period {payload.period} already exists",
        ) from exc
    await prefill_allocations(session, period)
    detail = await read_period(session, period)
    await session.commit()
    return detail


@router.get("/budget-periods", response_model=list[BudgetPeriodRead])
async def list_budget_periods(session: Session) -> Sequence[BudgetPeriod]:
    """Lists every budget period, earliest month first."""
    result = await session.scalars(
        select(BudgetPeriod).order_by(BudgetPeriod.period).execution_options(populate_existing=True)
    )
    return result.all()


@router.get("/budget-periods/{period}", response_model=BudgetPeriodDetail)
async def read_budget_period(period: PeriodPath, session: Session) -> BudgetPeriodDetail:
    """Reads a period with its allocations, their total and whether it balances."""
    return await read_period(session, await get_period(session, period))


@router.patch("/budget-periods/{period}", response_model=BudgetPeriodDetail)
async def update_budget_period(
    period: PeriodPath, payload: BudgetPeriodUpdate, session: Session
) -> BudgetPeriodDetail:
    """Changes a period's expected income while it is planned or active."""
    found = await get_period(session, period, lock=True)
    require_open(found)
    require_non_negative(payload.expected_income_cents)
    found.expected_income_cents = payload.expected_income_cents
    await session.flush()
    detail = await read_period(session, found)
    await session.commit()
    return detail


@router.delete("/budget-periods/{period}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_budget_period(period: PeriodPath, session: Session) -> Response:
    """Deletes a planned period and its allocations; an active or closed one is a 409."""
    found = await get_period(session, period, lock=True)
    if found.state is not PeriodState.PLANNED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Budget period {period} is {found.state.value}; only a planned one can be deleted"
            ),
        )
    await session.delete(found)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/budget-periods/{period}/allocations/{category_id}", response_model=AllocationRead)
async def put_allocation(
    period: PeriodPath, category_id: IdPath, payload: AllocationSet, session: Session
) -> AllocationRead:
    """Sets or changes an expense category's allocation while the period is planned or active."""
    allocation = await set_allocation(session, period, category_id, payload.allocated_cents)
    await session.commit()
    return allocation


@router.delete(
    "/budget-periods/{period}/allocations/{category_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_allocation(period: PeriodPath, category_id: IdPath, session: Session) -> Response:
    """Removes a category's allocation while the period is planned or active."""
    await remove_allocation(session, period, category_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/budget-periods/{period}/activate", response_model=BudgetPeriodActivated)
async def activate_budget_period(period: PeriodPath, session: Session) -> BudgetPeriodActivated:
    """Activates a balanced planned period and closes every earlier unclosed one."""
    activated = await activate_period(session, period)
    await session.commit()
    return activated


@router.get("/budget-periods/{period}/status", response_model=BudgetStatus)
async def read_budget_status(period: PeriodPath, session: Session) -> BudgetStatus:
    """Reports a month's envelopes, income, uncategorized rows and whether it balances."""
    return await period_status(session, period)
