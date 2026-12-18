"""budget allocations and period constraints

Revision ID: a1f5c3d7e9b4
Revises: 4d8a1c7e3b92
Create Date: 2026-12-10 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1f5c3d7e9b4"
down_revision: str | Sequence[str] | None = "4d8a1c7e3b92"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERIOD_FORMAT = "period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'"


def upgrade() -> None:
    """Add per-category allocations, and constrain periods to a valid month and one active."""
    op.create_table(
        "budget_allocations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("budget_period_id", sa.Integer(), nullable=False),
        sa.Column("category_id", sa.Integer(), nullable=False),
        sa.Column("allocated_cents", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "allocated_cents >= 0", name=op.f("ck_budget_allocations_allocated_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["budget_period_id"],
            ["budget_periods.id"],
            name=op.f("fk_budget_allocations_budget_period_id_budget_periods"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_budget_allocations_category_id_categories"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_allocations")),
        sa.UniqueConstraint(
            "budget_period_id", "category_id", name=op.f("uq_budget_allocations_budget_period_id")
        ),
    )
    op.create_check_constraint(
        op.f("ck_budget_periods_period_format"), "budget_periods", sa.text(_PERIOD_FORMAT)
    )
    op.create_check_constraint(
        op.f("ck_budget_periods_expected_income_non_negative"),
        "budget_periods",
        sa.column("expected_income_cents") >= 0,
    )
    op.create_index(
        "uq_budget_periods_one_active",
        "budget_periods",
        ["state"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )


def downgrade() -> None:
    """Drop the allocations and the period constraints."""
    op.drop_index(
        "uq_budget_periods_one_active",
        table_name="budget_periods",
        postgresql_where=sa.text("state = 'active'"),
    )
    op.drop_constraint(
        op.f("ck_budget_periods_expected_income_non_negative"), "budget_periods", type_="check"
    )
    op.drop_constraint(op.f("ck_budget_periods_period_format"), "budget_periods", type_="check")
    op.drop_table("budget_allocations")
