#!/usr/bin/env bash
# Kraken's database beside KuCoin's, in the cluster of the tests: the rules of the simulator are
# tried in both (02 §7.12.10). After sql/roles.sql, which makes the roles of the two.
set -euo pipefail
cd "$(dirname "$0")/.."
host="${1:-/var/run/postgresql}"
export KBOT_INSTANCIA=kraken
uv run python - <<'PY' | psql -X -q -v ON_ERROR_STOP=1 -h "$host" -U postgres -d postgres -f -
from pathlib import Path

from kbot.db.roles import CREATE_DATABASE, database_of

text = Path("sql/roles.sql").read_text(encoding="utf-8")
print(database_of(text)[text.index(CREATE_DATABASE) :])
PY
KBOT_DB_ADMIN_URL="postgresql+psycopg://postgres@/kbot_kraken?host=$host" \
  uv run python tests/db/migra.py upgrade head
