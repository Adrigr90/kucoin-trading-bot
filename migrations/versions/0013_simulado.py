"""Phase 5, stage F5-E7a: what the simulated account needs.

Revision ID: 0013
Revises: 0012
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
