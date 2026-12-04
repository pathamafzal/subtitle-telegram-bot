"""Store the user's interface language independently of subtitle filters."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_0002"
down_revision = "20261204_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("interface_language", sa.String(2), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "interface_language")
