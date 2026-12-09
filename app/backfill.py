"""Normalizer backfill: rewrite stale descriptions from their raw text."""

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import NORMALIZER_VERSION, normalize_text
from app.models import CategoryRule, MatchType, Transaction
from app.rules import apply_rules, token_matches

_STALE = Transaction.normalizer_version < NORMALIZER_VERSION


@dataclass(frozen=True)
class DescriptionChange:
    """One row's stored description and what today's normalizer makes of its raw text."""

    transaction_id: int
    before: str
    after: str


@dataclass(frozen=True)
class RulePreview:
    """One stale rule in a dry run: its token and match count before and after a backfill.

    `matches_before` counts stored descriptions the current token matches; `matches_after`
    counts descriptions as today's normalizer would write them against the token the rule
    would carry. `wanted` is the re-derived token, which differs from `token_after` only
    on a collision."""

    rule_id: int
    match_type: MatchType
    token_before: str
    token_after: str
    wanted: str
    matches_before: int
    matches_after: int
    collision: bool

    @property
    def orphaned(self) -> bool:
        """True when the rule matches some rows now and would match none after."""
        return self.matches_before > 0 and self.matches_after == 0


@dataclass(frozen=True)
class BackfillPreview:
    """What a backfill would do: stale rows, how many would change, a few examples, the rules."""

    stale: int
    changed: int
    samples: list[DescriptionChange]
    rules: list[RulePreview]


async def preview_backfill(session: AsyncSession, *, sample_size: int) -> BackfillPreview:
    """Count the stale rows, sample the changes and size each stale rule's effect, writing nothing.

    One streamed pass over every stored row serves both: the stale-row tallies, and each
    rule's match count against the stored description and against what today's normalizer
    would write."""
    plan = await plan_rederivation(session)
    before: Counter[int] = Counter()
    after: Counter[int] = Counter()
    stmt = select(
        Transaction.id,
        Transaction.description,
        Transaction.raw_description,
        Transaction.normalizer_version,
    ).order_by(Transaction.id)
    stale = changed = 0
    samples: list[DescriptionChange] = []
    async for row_id, stored, raw, version in await session.stream(stmt):
        now = normalize_text(raw)
        for change in plan:
            if token_matches(change.match_type, change.before, stored):
                before[change.rule_id] += 1
            if token_matches(change.match_type, change.after, now):
                after[change.rule_id] += 1
        if version >= NORMALIZER_VERSION:
            continue
        stale += 1
        if now == stored:
            continue
        changed += 1
        if len(samples) < sample_size:
            samples.append(DescriptionChange(row_id, stored, now))
    rules = [
        RulePreview(
            rule_id=change.rule_id,
            match_type=change.match_type,
            token_before=change.before,
            token_after=change.after,
            wanted=change.wanted,
            matches_before=before[change.rule_id],
            matches_after=after[change.rule_id],
            collision=change.collision,
        )
        for change in plan
    ]
    return BackfillPreview(stale, changed, samples, rules)


async def backfill_batch(session: AsyncSession, *, limit: int) -> int:
    """Rewrite up to `limit` stale rows, lowest id first, returning how many were rewritten."""
    stmt = (
        select(Transaction.id, Transaction.raw_description)
        .where(_STALE)
        .order_by(Transaction.id)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return 0
    await session.execute(
        update(Transaction),
        [
            {
                "id": row_id,
                "description": normalize_text(raw),
                "normalizer_version": NORMALIZER_VERSION,
            }
            for row_id, raw in rows
        ],
    )
    return len(rows)


@dataclass(frozen=True)
class RuleRederivation:
    """What re-derivation does to one rule below the current normalizer version.

    `wanted` is the token the normalizer makes of the source row's raw text, or the
    stored token when the rule has no source or the result is empty. `after` is the
    token the rule carries once stamped: `wanted`, unless it collides with another
    rule's token, in which case the rule keeps `before`."""

    rule_id: int
    match_type: MatchType
    before: str
    wanted: str
    after: str
    collision: bool


@dataclass(frozen=True)
class RederiveResult:
    """The outcome of re-deriving rules: each rule touched, and rows the apply run categorized."""

    rules: list[RuleRederivation]
    categorized: int

    @property
    def collisions(self) -> list[RuleRederivation]:
        """The rules that kept their old token because the new one was taken."""
        return [change for change in self.rules if change.collision]


async def plan_rederivation(session: AsyncSession) -> list[RuleRederivation]:
    """Work out, in id order, what re-deriving every rule below the current version would do.

    A rule with a source row takes `normalize_text(source.raw_description)` as its token. A
    rule without one, or whose re-derived token is empty, keeps its token. A re-derived token
    equal to any other rule's token of the same match type, as stored or as assigned earlier in
    the plan, is a collision: the rule keeps its old token. Writes nothing."""
    stale = (
        await session.scalars(
            select(CategoryRule)
            .where(CategoryRule.normalizer_version < NORMALIZER_VERSION)
            .order_by(CategoryRule.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    if not stale:
        return []

    taken = {
        (token, match_type): rule_id
        for rule_id, token, match_type in await session.execute(
            select(CategoryRule.id, CategoryRule.match_token, CategoryRule.match_type)
        )
    }
    source_ids = [rule.source_transaction_id for rule in stale if rule.source_transaction_id]
    raw_by_source = {
        row_id: raw
        for row_id, raw in await session.execute(
            select(Transaction.id, Transaction.raw_description).where(
                Transaction.id.in_(source_ids)
            )
        )
    }

    plan: list[RuleRederivation] = []
    for rule in stale:
        raw = raw_by_source.get(rule.source_transaction_id) if rule.source_transaction_id else None
        wanted = (normalize_text(raw) if raw is not None else "") or rule.match_token
        collision = wanted != rule.match_token and (wanted, rule.match_type) in taken
        if wanted != rule.match_token and not collision:
            taken[(wanted, rule.match_type)] = rule.id
        plan.append(
            RuleRederivation(
                rule_id=rule.id,
                match_type=rule.match_type,
                before=rule.match_token,
                wanted=wanted,
                after=rule.match_token if collision else wanted,
                collision=collision,
            )
        )
    return plan


async def rederive_rules(session: AsyncSession) -> RederiveResult:
    """Re-derive every rule below the current version, stamp it, then run all rules once.

    Run it after the rows are rewritten, so the apply run sees current descriptions."""
    plan = await plan_rederivation(session)
    for change in plan:
        await session.execute(
            update(CategoryRule)
            .where(CategoryRule.id == change.rule_id)
            .values(match_token=change.after, normalizer_version=NORMALIZER_VERSION)
            .execution_options(synchronize_session="fetch")
        )
    return RederiveResult(rules=plan, categorized=await apply_rules(session))
