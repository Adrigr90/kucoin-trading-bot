"""Phase 5, stage F5-E6a: what the services of the risk and of the broker keep in PostgreSQL.

Revision ID: 0010
Revises: 0009
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
