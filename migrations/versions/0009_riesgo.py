"""Phase 5, stage F5-E5a: the transactional layer of the risk in PostgreSQL.

Revision ID: 0009
Revises: 0008
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
