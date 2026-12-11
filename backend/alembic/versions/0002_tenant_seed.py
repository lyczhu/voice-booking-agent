"""Seed the tenant from the environment; a no-op when its identity values are absent."""

from collections.abc import Sequence

from alembic import op

from voice_booking.bootstrap import bootstrap_tenant
from voice_booking.config import Settings

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bootstrap_tenant(op.get_bind(), Settings())


def downgrade() -> None:
    # The seed row is environment-derived data that bootstrap recreates on the next run;
    # removing the table itself belongs to the initial migration's downgrade.
    pass