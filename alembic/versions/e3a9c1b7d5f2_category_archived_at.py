"""category archived_at

Revision ID: e3a9c1b7d5f2
Revises: a1f5c3d7e9b4
Create Date: 2026-12-10 09:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3a9c1b7d5f2"
down_revision: str | Sequence[str] | None = "a1f5c3d7e9b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the deactivation timestamp; null means the category is active."""
    op.add_column("categories", sa.Column("archived_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    """Drop the deactivation timestamp.

    Every deactivated category becomes active again and its dormant rules resume, so list
    the deactivated categories first if that state has to be restored afterwards."""
    op.drop_column("categories", "archived_at")
