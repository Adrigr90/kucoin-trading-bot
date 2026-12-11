"""Phase 5, stage F5-E1b: the ledger in PostgreSQL.

Revision ID: 0006
Revises: 0005
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
