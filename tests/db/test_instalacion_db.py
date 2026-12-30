"""What ``deploy/install/12_simulado_kraken.sh`` asks the base for (02 §7.12.8), over the schema
of the code: a name that is not there would only be seen with the server half installed.

Rules, as "IN<n> | what failed":
  IN1 each query of the script is one that the base accepts, and those of a wait say t or f;
  IN2 each function that it names as of one identity is of it, and of no other of the four.
"""

from __future__ import annotations

import re
from pathlib import Path

import psycopg
import pytest

from tests.db.test_resultados import check

pytestmark = pytest.mark.db

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "install" / "12_simulado_kraken.sh"
BLOCKS = re.compile(r"^([^\n]*)<<'SQL'[^\n]*\n(.*?)\nSQL\n", re.M | re.S)
GIVEN = {":'since'": "'2025-01-01T00:00:00Z'", ":'name'": "'x'"}
USERS = ("kbot_risk", "kbot_broker", "kbot_watchdog", "kbot_strategy")


def queries(who: str = "kbot_risk") -> list[tuple[str, str]]:
    """Each one with the line that gives it, and its variables as psql would put them."""
    found = []
    for line, query in BLOCKS.findall(SCRIPT.read_text(encoding="utf-8")):
        for name, value in {**GIVEN, ":'who'": f"'{who}'"}.items():
            query = query.replace(name, value)
        found.append((line.strip(), re.sub(r"(?<!:):paper\b", "1", query)))
    return found


def test_each_query_is_accepted(admin: psycopg.Connection) -> None:
    given = queries()
    waits = [line for line, _ in given if line.startswith("wait_for")]
    check("IN1", len(given) >= 9 and len(waits) >= 5, f"only {len(given)}, {len(waits)} waits")
    for line, query in given:
        try:
            rows = admin.execute(query).fetchall()  # type: ignore[arg-type]
        except psycopg.Error as error:
            raise AssertionError(f"IN1 | {line}: {error}") from error
        if line in waits:
            check("IN1", [type(v) for row in rows for v in row] == [bool], f"{line}: {rows}")


def test_what_is_of_another_is_not_theirs(admin: psycopg.Connection) -> None:
    def query(who: str) -> str:
        [found] = [q for _, q in queries(who) if "has_function_privilege" in q]
        return found

    named = re.findall(r"\('(\w+)', '(\w+)', '(kbot_\w+)'\)", query("kbot_risk"))
    check("IN2", len(named) >= 6, f"it names {named}")
    for schema, name, whose in named:
        found = admin.execute(
            "SELECT r.rolname FROM pg_proc p, pg_roles r WHERE p.pronamespace = %s::regnamespace"
            " AND p.proname = %s AND r.rolname = ANY (%s)"
            " AND has_function_privilege(r.oid, p.oid, 'EXECUTE')",
            (schema, name, [*USERS, "kbot_ingest"]),
        ).fetchall()
        check("IN2", found == [(whose,)], f"{schema}.{name} is of {found}, and not of {whose}")
    for user in USERS:
        rows = admin.execute(query(user)).fetchall()  # type: ignore[arg-type]
        check("IN2", rows == [(None,)], f"{user} can call {rows}")
