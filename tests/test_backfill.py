"""Tests for the normalizer backfill command (P2-D3)."""

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backfill import (
    DescriptionChange,
    RulePreview,
    backfill_batch,
    preview_backfill,
    rederive_rules,
)
from app.cli import _print_preview, build_parser
from app.ingest import NORMALIZER_VERSION, normalize_text
from app.models import CategorizedBy, CategoryRule, MatchType, Transaction
from app.void import void_batch
from tests.factories import (
    make_account,
    make_category,
    make_import_batch,
    make_rule,
    make_transaction,
)

RAW = "BEA, Albert Heijn 1234 Amsterdam"
NORMALIZED = "albert heijn amsterdam"
STALE_VERSION = NORMALIZER_VERSION - 1


async def _stale(session: AsyncSession, raw: str = RAW, **kwargs: Any) -> Transaction:
    """A row normalized by an older version, its description out of date."""
    return await make_transaction(
        session,
        **{
            "raw_description": raw,
            "description": "old normalized text",
            "normalizer_version": STALE_VERSION,
            **kwargs,
        },
    )


async def _reload(session: AsyncSession, row: Transaction) -> Transaction:
    """Rereads the row's columns from the database."""
    await session.refresh(row)
    return row


async def _stale_rule(
    session: AsyncSession, token: str = "old normalized text", **kwargs: Any
) -> CategoryRule:
    """An exact rule whose token an older normalizer produced."""
    return await make_rule(
        session,
        match_token=token,
        match_type=MatchType.EXACT,
        normalizer_version=STALE_VERSION,
        **kwargs,
    )


async def _reload_rule(session: AsyncSession, rule: CategoryRule) -> CategoryRule:
    """Rereads the rule's columns from the database."""
    await session.refresh(rule)
    return rule


def test_fixture_raw_text_normalizes_as_expected() -> None:
    assert normalize_text(RAW) == NORMALIZED


async def test_backfill_rewrites_a_stale_description_from_the_raw_text(
    session: AsyncSession,
) -> None:
    row = await _stale(session)

    rewritten = await backfill_batch(session, limit=500)

    assert rewritten == 1
    row = await _reload(session, row)
    assert row.description == NORMALIZED
    assert row.normalizer_version == NORMALIZER_VERSION
    assert row.raw_description == RAW


async def test_backfill_leaves_current_rows_alone(session: AsyncSession) -> None:
    current = await make_transaction(
        session,
        raw_description=RAW,
        description="hand-checked",
        normalizer_version=NORMALIZER_VERSION,
    )

    assert await backfill_batch(session, limit=500) == 0

    current = await _reload(session, current)
    assert current.description == "hand-checked"


async def test_backfill_never_touches_categories(session: AsyncSession) -> None:
    category = await make_category(session)
    row = await _stale(session, category_id=category.id, categorized_by=CategorizedBy.MANUAL)

    await backfill_batch(session, limit=500)

    row = await _reload(session, row)
    assert row.category_id == category.id
    assert row.categorized_by is CategorizedBy.MANUAL


async def test_backfill_stops_at_the_limit_and_resumes(session: AsyncSession) -> None:
    account = await make_account(session)
    rows = [await _stale(session, account=account) for _ in range(3)]

    assert await backfill_batch(session, limit=2) == 2
    versions = [(await _reload(session, row)).normalizer_version for row in rows]
    assert sorted(versions) == [STALE_VERSION, NORMALIZER_VERSION, NORMALIZER_VERSION]

    assert await backfill_batch(session, limit=2) == 1
    assert await backfill_batch(session, limit=2) == 0
    for row in rows:
        assert (await _reload(session, row)).description == NORMALIZED


async def test_backfill_bumps_rows_whose_text_does_not_change(session: AsyncSession) -> None:
    row = await make_transaction(
        session, raw_description=RAW, description=NORMALIZED, normalizer_version=STALE_VERSION
    )

    assert await backfill_batch(session, limit=500) == 1

    assert (await _reload(session, row)).normalizer_version == NORMALIZER_VERSION


async def test_dry_run_reports_counts_and_samples_without_writing(session: AsyncSession) -> None:
    changing = await _stale(session)
    same = await make_transaction(
        session, raw_description=RAW, description=NORMALIZED, normalizer_version=STALE_VERSION
    )

    preview = await preview_backfill(session, sample_size=5)

    assert preview.stale == 2
    assert preview.changed == 1
    assert preview.samples == [
        DescriptionChange(
            transaction_id=changing.id, before="old normalized text", after=NORMALIZED
        )
    ]
    for row in (changing, same):
        assert (await _reload(session, row)).normalizer_version == STALE_VERSION


async def test_dry_run_caps_the_samples(session: AsyncSession) -> None:
    account = await make_account(session)
    for _ in range(4):
        await _stale(session, account=account)

    preview = await preview_backfill(session, sample_size=2)

    assert preview.changed == 4
    assert len(preview.samples) == 2


async def test_dry_run_on_a_current_database_reports_nothing(session: AsyncSession) -> None:
    await make_transaction(session)

    preview = await preview_backfill(session, sample_size=5)

    assert (preview.stale, preview.changed, preview.samples) == (0, 0, [])


def test_backfill_parser_defaults() -> None:
    args = build_parser().parse_args(["backfill"])

    assert args.command == "backfill"
    assert args.dry_run is False
    assert args.batch_size == 500


def test_backfill_parser_flags() -> None:
    args = build_parser().parse_args(["backfill", "--dry-run", "--batch-size", "50"])

    assert args.dry_run is True
    assert args.batch_size == 50


@pytest.mark.parametrize("size", ["0", "-1"])
def test_backfill_parser_rejects_a_non_positive_batch_size(size: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["backfill", "--batch-size", size])


async def test_rederiving_takes_a_learned_rules_token_from_its_source_row(
    session: AsyncSession,
) -> None:
    source = await _stale(session)
    rule = await _stale_rule(session, source_transaction_id=source.id)

    result = await rederive_rules(session)

    rule = await _reload_rule(session, rule)
    assert (rule.match_token, rule.normalizer_version) == (NORMALIZED, NORMALIZER_VERSION)
    assert [(c.rule_id, c.before, c.after) for c in result.rules] == [
        (rule.id, "old normalized text", NORMALIZED)
    ]
    assert result.collisions == []


async def test_rederiving_keeps_a_hand_typed_rules_token_and_stamps_it(
    session: AsyncSession,
) -> None:
    rule = await _stale_rule(session, "albert heijn")

    await rederive_rules(session)

    rule = await _reload_rule(session, rule)
    assert (rule.match_token, rule.normalizer_version) == ("albert heijn", NORMALIZER_VERSION)


async def test_rederiving_keeps_the_token_of_a_rule_whose_source_batch_was_voided(
    session: AsyncSession,
) -> None:
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    source = await _stale(session, account=account, import_batch_id=batch.id)
    rule = await _stale_rule(session, source_transaction_id=source.id)
    await void_batch(session, batch.id, "wrong file")

    await rederive_rules(session)

    rule = await _reload_rule(session, rule)
    assert rule.source_transaction_id is None
    assert (rule.match_token, rule.normalizer_version) == (
        "old normalized text",
        NORMALIZER_VERSION,
    )


async def test_rederiving_keeps_the_token_when_the_new_one_is_empty(
    session: AsyncSession,
) -> None:
    source = await _stale(session, raw="SEPA 123456")
    rule = await _stale_rule(session, source_transaction_id=source.id)

    result = await rederive_rules(session)

    rule = await _reload_rule(session, rule)
    assert (rule.match_token, rule.normalizer_version) == (
        "old normalized text",
        NORMALIZER_VERSION,
    )
    assert result.collisions == []


async def test_a_collision_with_a_stored_rule_keeps_the_old_token_and_is_reported(
    session: AsyncSession,
) -> None:
    source = await _stale(session)
    rule = await _stale_rule(session, source_transaction_id=source.id)
    holder = await make_rule(session, match_token=NORMALIZED, match_type=MatchType.EXACT)
    contains = await make_rule(session, match_token=NORMALIZED)

    result = await rederive_rules(session)

    rule = await _reload_rule(session, rule)
    assert (rule.match_token, rule.normalizer_version) == (
        "old normalized text",
        NORMALIZER_VERSION,
    )
    assert [(c.rule_id, c.wanted, c.after) for c in result.collisions] == [
        (rule.id, NORMALIZED, "old normalized text")
    ]
    assert (await _reload_rule(session, holder)).match_token == NORMALIZED
    assert (await _reload_rule(session, contains)).match_token == NORMALIZED


async def test_two_rules_deriving_the_same_token_collide_on_the_second(
    session: AsyncSession,
) -> None:
    first_source = await _stale(session)
    second_source = await _stale(session)
    first = await _stale_rule(session, "first old", source_transaction_id=first_source.id)
    second = await _stale_rule(session, "second old", source_transaction_id=second_source.id)

    result = await rederive_rules(session)

    assert (await _reload_rule(session, first)).match_token == NORMALIZED
    assert (await _reload_rule(session, second)).match_token == "second old"
    assert [c.rule_id for c in result.collisions] == [second.id]


async def test_rederiving_then_applies_the_rules_to_uncategorized_rows(
    session: AsyncSession,
) -> None:
    source = await _stale(session)
    rule = await _stale_rule(session, source_transaction_id=source.id)
    waiting = await make_transaction(session, description=NORMALIZED)

    result = await rederive_rules(session)

    assert result.categorized == 1
    waiting = await _reload(session, waiting)
    assert (waiting.category_id, waiting.categorized_by) == (rule.category_id, CategorizedBy.RULE)


async def test_rederiving_leaves_current_rules_alone(session: AsyncSession) -> None:
    source = await make_transaction(session, raw_description=RAW, description="hand-checked")
    rule = await make_rule(session, match_token="hand-checked", source_transaction_id=source.id)

    result = await rederive_rules(session)

    assert result.rules == []
    assert (await _reload_rule(session, rule)).match_token == "hand-checked"


async def test_dry_run_sizes_each_stale_rule_and_flags_orphans_and_collisions(
    session: AsyncSession, capsys: pytest.CaptureFixture[str]
) -> None:
    learned_source = await _stale(session)
    await _stale(session)
    learned = await _stale_rule(session, source_transaction_id=learned_source.id)
    await _stale(session, raw="Something Else 5555", description="gone token")
    orphan = await _stale_rule(session, "gone token")
    collider_source = await _stale(session)
    await _stale(session, raw="c old", description="c old")
    collider = await _stale_rule(session, "c old", source_transaction_id=collider_source.id)
    current = await make_rule(session, match_token="untouched")
    rows_before = [
        tuple(r)
        for r in (
            await session.execute(
                select(
                    Transaction.id, Transaction.description, Transaction.normalizer_version
                ).order_by(Transaction.id)
            )
        )
    ]
    rules_before = [
        tuple(r)
        for r in (
            await session.execute(
                select(
                    CategoryRule.id, CategoryRule.match_token, CategoryRule.normalizer_version
                ).order_by(CategoryRule.id)
            )
        )
    ]

    preview = await preview_backfill(session, sample_size=5)

    assert preview.rules == [
        RulePreview(
            learned.id, MatchType.EXACT, "old normalized text", NORMALIZED, NORMALIZED, 3, 3, False
        ),
        RulePreview(
            orphan.id, MatchType.EXACT, "gone token", "gone token", "gone token", 1, 0, False
        ),
        RulePreview(collider.id, MatchType.EXACT, "c old", "c old", NORMALIZED, 1, 1, True),
    ]
    assert [rule.orphaned for rule in preview.rules] == [False, True, False]
    assert current.id not in [rule.rule_id for rule in preview.rules]

    _print_preview(preview)
    lines = capsys.readouterr().out.splitlines()
    assert f" rule #{orphan.id} would be orphaned: it would match no rows" in lines
    assert f" rule #{collider.id} collides: {NORMALIZED!r} is taken, it would keep 'c old'" in lines
    assert sum("orphaned" in line for line in lines) == 1
    assert sum("collides" in line for line in lines) == 1

    assert rows_before == [
        tuple(r)
        for r in (
            await session.execute(
                select(
                    Transaction.id, Transaction.description, Transaction.normalizer_version
                ).order_by(Transaction.id)
            )
        )
    ]
    assert rules_before == [
        tuple(r)
        for r in (
            await session.execute(
                select(
                    CategoryRule.id, CategoryRule.match_token, CategoryRule.normalizer_version
                ).order_by(CategoryRule.id)
            )
        )
    ]


async def test_dry_run_with_no_stale_rules_lists_no_rules(session: AsyncSession) -> None:
    await make_rule(session)

    assert (await preview_backfill(session, sample_size=5)).rules == []
