"""Phase 5, stage F5-E3b: the feed of the simulator in PostgreSQL.

Revision ID: 0008
Revises: 0007
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
