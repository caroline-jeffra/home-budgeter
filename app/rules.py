"""Category rules: explicit, deterministic matching against normalized descriptions."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    CategorizedBy,
    Category,
    CategoryRule,
    MatchType,
    Transaction,
    TransactionSplit,
    TransferMatchRow,
)


def token_matches(match_type: MatchType, token: str, description: str) -> bool:
    """True when `description`, already normalized, satisfies a token of the given type."""
    if match_type is MatchType.EXACT:
        return description == token
    return token in description


def matches(rule: CategoryRule, description: str) -> bool:
    """True when `description`, already normalized, satisfies the rule."""
    return token_matches(rule.match_type, rule.match_token, description)


def precedence(rule: CategoryRule) -> tuple[int, int, int, int]:
    """Sort key, strongest rule first.

    Exact beats contains, a longer token beats a shorter one, then the rule
    applied more often wins, then the older rule."""
    return (
        0 if rule.match_type is MatchType.EXACT else 1,
        -len(rule.match_token),
        -rule.times_applied,
        rule.id,
    )


def best_rule(ordered: Iterable[CategoryRule], description: str) -> CategoryRule | None:
    """The first rule in precedence order that matches, if any."""
    return next((rule for rule in ordered if matches(rule, description)), None)


def candidates(rules: Sequence[CategoryRule]) -> ColumnElement[bool]:
    """SQL prefilter: rows some rule might match. `matches` makes the real decision."""
    exact = [rule.match_token for rule in rules if rule.match_type is MatchType.EXACT]
    return or_(
        Transaction.description.in_(exact),
        *(
            Transaction.description.contains(rule.match_token, autoescape=True)
            for rule in rules
            if rule.match_type is MatchType.CONTAINS
        ),
    )


async def learn_rule(session: AsyncSession, transaction: Transaction) -> int | None:
    """Save the exact rule that a hand categorization teaches, returning its id.

    One `INSERT ... ON CONFLICT DO UPDATE` on the (token, type) constraint: an
    existing exact rule for the row's normalized description is repointed to the
    row's category and source, otherwise one is created. The token is the row's
    stored description, so the rule takes the row's `normalizer_version`. A row
    with no category or an empty description teaches nothing and returns None."""
    if transaction.category_id is None or not transaction.description:
        return None
    insertion = insert(CategoryRule).values(
        category_id=transaction.category_id,
        match_token=transaction.description,
        match_type=MatchType.EXACT,
        source_transaction_id=transaction.id,
        normalizer_version=transaction.normalizer_version,
    )
    statement = insertion.on_conflict_do_update(
        index_elements=[CategoryRule.match_token, CategoryRule.match_type],
        set_={
            "category_id": insertion.excluded.category_id,
            "source_transaction_id": insertion.excluded.source_transaction_id,
            "normalizer_version": insertion.excluded.normalizer_version,
        },
    ).returning(CategoryRule.id)
    rule_id: int = (await session.execute(statement)).scalar_one()
    return rule_id


async def apply_rules_by_rule(
    session: AsyncSession, *, import_batch_id: int | None = None
) -> Counter[int]:
    """Categorize uncategorized transactions by rule, returning how many each rule categorized.

    Only rules whose category is active run; a rule of a deactivated category is dormant.

    Rows already categorized are never touched, nor are rows a person cleared by
    hand, nor rows split across categories, nor rows a transfer match owns. The candidate
    rows are locked in id order.
    `import_batch_id` limits the run to one import. Each rule's `times_applied` is
    incremented in SQL and the loaded rules are refreshed."""
    rules = sorted(
        (
            await session.scalars(
                select(CategoryRule)
                .join(Category, Category.id == CategoryRule.category_id)
                .where(Category.archived_at.is_(None))
                .execution_options(populate_existing=True)
            )
        ).all(),
        key=precedence,
    )
    applied: Counter[int] = Counter()
    if not rules:
        return applied

    split_up = (
        select(TransactionSplit.transaction_id)
        .group_by(TransactionSplit.transaction_id)
        .having(func.count() > 1)
    )
    query = select(Transaction).where(
        Transaction.category_id.is_(None),
        Transaction.categorized_by.is_(None),
        Transaction.id.not_in(split_up),
        Transaction.id.not_in(select(TransferMatchRow.transaction_id)),
        candidates(rules),
    )
    if import_batch_id is not None:
        query = query.where(Transaction.import_batch_id == import_batch_id)
    # Locked in id order: a row a person categorizes concurrently is re-checked against the
    # conditions above once its lock is free, so a rule never overwrites that choice.
    query = (
        query.order_by(Transaction.id)
        .with_for_update(of=Transaction)
        .execution_options(populate_existing=True)
    )

    by_category: defaultdict[int, list[int]] = defaultdict(list)
    for row in (await session.scalars(query)).all():
        rule = best_rule(rules, row.description)
        if rule is None:
            continue
        row.category_id = rule.category_id
        row.categorized_by = CategorizedBy.RULE
        applied[rule.id] += 1
        by_category[rule.category_id].append(row.id)

    await session.flush()
    for rule_id, count in applied.items():
        await session.execute(
            update(CategoryRule)
            .where(CategoryRule.id == rule_id)
            .values(times_applied=CategoryRule.times_applied + count)
            .execution_options(synchronize_session="fetch")
        )
    for category_id, transaction_ids in by_category.items():
        await session.execute(
            update(TransactionSplit)
            .where(TransactionSplit.transaction_id.in_(transaction_ids))
            .values(category_id=category_id)
        )
    return applied


async def apply_rules(session: AsyncSession, *, import_batch_id: int | None = None) -> int:
    """Run every rule over the uncategorized transactions, returning how many were categorized."""
    return sum((await apply_rules_by_rule(session, import_batch_id=import_batch_id)).values())
