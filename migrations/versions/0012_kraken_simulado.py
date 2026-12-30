"""Phase 5, stage F5-K2a: what the simulated with Kraken needs in its own database.

Revision ID: 0012
Revises: 0011
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
