"""Category rules: explicit, deterministic matching against normalized descriptions."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence

from sqlalchemy import ColumnElement, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CategorizedBy, CategoryRule, MatchType, Transaction, TransactionSplit


def matches(rule: CategoryRule, description: str) -> bool:
    """True when `description`, already normalized, satisfies the rule."""
    if rule.match_type is MatchType.EXACT:
        return description == rule.match_token
    return rule.match_token in description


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


async def apply_rules(session: AsyncSession, *, import_batch_id: int | None = None) -> int:
    """Categorize uncategorized transactions by rule, returning how many were categorized.

    Rows already categorized are never touched, nor are rows split across
    categories. `import_batch_id` limits the run to one import."""
    rules = sorted((await session.scalars(select(CategoryRule))).all(), key=precedence)
    if not rules:
        return 0

    split_up = (
        select(TransactionSplit.transaction_id)
        .group_by(TransactionSplit.transaction_id)
        .having(func.count() > 1)
    )
    query = select(Transaction).where(
        Transaction.category_id.is_(None),
        Transaction.id.not_in(split_up),
        candidates(rules),
    )
    if import_batch_id is not None:
        query = query.where(Transaction.import_batch_id == import_batch_id)

    applied: Counter[int] = Counter()
    by_category: defaultdict[int, list[int]] = defaultdict(list)
    for row in (await session.scalars(query)).all():
        rule = best_rule(rules, row.description)
        if rule is None:
            continue
        row.category_id = rule.category_id
        row.categorized_by = CategorizedBy.RULE
        applied[rule.id] += 1
        by_category[rule.category_id].append(row.id)

    for rule in rules:
        rule.times_applied += applied[rule.id]
    await session.flush()
    for category_id, transaction_ids in by_category.items():
        await session.execute(
            update(TransactionSplit)
            .where(TransactionSplit.transaction_id.in_(transaction_ids))
            .values(category_id=category_id)
        )
    return sum(applied.values())
