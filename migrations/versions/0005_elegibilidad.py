"""Phase 2, stage E4c-4b: the eligibility of a day, its proof, and the retirement.

Revision ID: 0005
Revises: 0004
"""

from pathlib import Path

from kbot.db.sqlfile import execute_sql_file

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file(Path(__file__).with_suffix(".sql"))


def downgrade() -> None:
    raise NotImplementedError("downgrades are not supported; write a new migration instead")
