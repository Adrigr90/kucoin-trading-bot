"""Mutation testing of the ledger in PostgreSQL (02 §5.8.8, mutants 18, 21 and 23; F5-E1b).

Each mutant changes the installed database of the CI, a function of the ``0006`` or its
triggers, runs ``tests/db/test_ledger.py`` against it and puts the original back, also when
the run fails or is stopped; it then checks that every definition it touched is the original
again. First the tests run without a mutant, and they must pass.

A mutant is caught only when pytest ends with 1 and the test that holds its rule is among the
failures; any other end, or an error of a test (not a failure), measures nothing: it is shown
as ERROR and the tool ends with 2. A mutant that the tests do not catch ends it with 1.

Usage, in the CI after the tests (as ``postgres`` on the socket of ``KBOT_PGHOST``, with
``KBOT_TEST_DB=1``; never while other tests use that database)::

    python -m tools.mutantes_ledger_db
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psycopg

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "migrations" / "versions" / "0006_ledger.sql"
TESTS = "tests/db/test_ledger.py"
POST_EVENT = "ledger.post_event(int8, jsonb)"
CHECK_GROUP = "ledger.check_group()"
GROUP_TRIGGERS = ("events_grupo", "journal_grupo", "postings_grupo", "closures_grupo")


@dataclass(frozen=True)
class Mutant:
    number: str
    name: str
    rule: str  # the test that must fail
    function: str | None = None  # a function changed by one replacement
    old: str = ""
    new: str = ""
    drop: tuple[str, ...] = ()  # or triggers dropped


MUTANTS = (
    Mutant(
        "18",
        "la huella ignorada en la idempotencia",
        "test_the_same_request_gives_its_group_and_another_conflicts",
        POST_EVENT,
        "IF v_existing_sha256 IS DISTINCT FROM p_event ->> 'request_sha256' THEN",
        "IF false THEN",
    ),
    Mutant(
        "21",
        "el recuento del grupo ignorado al confirmar",
        "test_only_a_whole_group_commits",
        CHECK_GROUP,
        "IF (SELECT count(*) FROM ledger.journal j WHERE j.event_id = v_event_id) <> v_count\n"
        "        OR EXISTS (\n"
        "            SELECT 1 FROM ledger.journal j\n"
        "            WHERE j.event_id = v_event_id AND j.ordinal >= v_count\n"
        "        )\n"
        "    THEN",
        "IF false THEN",
    ),
    Mutant(
        "23",
        "la comprobación encolada solo desde los eventos y los asientos",
        "test_only_a_whole_group_commits",
        drop=("postings_grupo", "closures_grupo"),
    ),
    Mutant(
        "23a",
        "sin encolar desde los apuntes",
        "test_only_a_whole_group_commits",
        drop=("postings_grupo",),
    ),
    Mutant(
        "23b",
        "sin encolar desde los cierres",
        "test_only_a_whole_group_commits",
        drop=("closures_grupo",),
    ),
)


def _connect() -> psycopg.Connection:
    host = os.environ.get("KBOT_PGHOST", "/var/run/postgresql")
    return psycopg.connect(host=host, dbname="kbot", user="postgres", autocommit=True)


def _function(conn: psycopg.Connection, signature: str) -> str:
    row = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()
    if row is None:
        raise RuntimeError(f"no existe {signature}")
    return str(row[0])


def _triggers(conn: psycopg.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t"
        " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'ledger' AND t.tgname = ANY(%s)",
        (list(GROUP_TRIGGERS),),
    ).fetchall()
    return {str(name): str(definition) for name, definition in rows}


def _state(conn: psycopg.Connection) -> tuple[str, str, dict[str, str]]:
    return _function(conn, POST_EVENT), _function(conn, CHECK_GROUP), _triggers(conn)


def _apply(conn: psycopg.Connection, mutant: Mutant) -> None:
    if mutant.function is not None:
        text = _function(conn, mutant.function)
        if text.count(mutant.old) != 1:
            raise RuntimeError(f"mutante {mutant.number}: el texto no aparece una sola vez")
        conn.execute(text.replace(mutant.old, mutant.new))
    for name in mutant.drop:
        table = name.removesuffix("_grupo")
        conn.execute(f"DROP TRIGGER {name} ON ledger.{table}")


def _restore(conn: psycopg.Connection, original: tuple[str, str, dict[str, str]]) -> None:
    post_event, check_group, triggers = original
    conn.execute(post_event)
    conn.execute(check_group)
    present = _triggers(conn)
    for name, definition in triggers.items():
        if name not in present:
            conn.execute(definition)
    if _state(conn) != original:
        raise RuntimeError("la base no ha vuelto a su definición original")


def _run() -> tuple[int, set[str], set[str]]:
    """pytest on the ledger tests: its exit code, the failed tests and the tests in error,
    read from its short summary (``-ra`` in pyproject)."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", TESTS],
        cwd=REPO,
        check=False,
        capture_output=True,
        text=True,
    )
    failed: set[str] = set()
    broken: set[str] = set()
    for line in done.stdout.splitlines():
        verdict, _, rest = line.partition(" ")
        if verdict in ("FAILED", "ERROR") and "::" in rest:
            name = rest.split("::", 1)[1].split(" ")[0].split("[")[0]
            (failed if verdict == "FAILED" else broken).add(name)
    return done.returncode, failed, broken


def measure(
    mutants: tuple[Mutant, ...] = MUTANTS,
    run: Callable[[], tuple[int, set[str], set[str]]] = _run,
) -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []
    code, failed, broken = run()
    if code != 0 or failed or broken:
        return [("ERROR", f"sin mutante: pytest termina con {code}, {sorted(failed | broken)}")]
    lines.append(("BIEN", "sin mutante: las pruebas pasan"))
    with _connect() as conn:
        original = _state(conn)
        if set(original[2]) != set(GROUP_TRIGGERS):
            return [("ERROR", f"faltan disparadores del grupo: {sorted(original[2])}")]
        for mutant in mutants:
            try:
                _apply(conn, mutant)
                code, failed, broken = run()
            finally:
                _restore(conn, original)
            label = f"{mutant.number} ({mutant.name})"
            if code == 1 and not broken and mutant.rule in failed:
                lines.append(("CAZADO", f"{label}: falla {', '.join(sorted(failed))}"))
            elif code == 0:
                lines.append(("VIVO", f"{label}: las pruebas pasan"))
            else:
                lines.append(("ERROR", f"{label}: pytest {code}, {sorted(failed | broken)}"))
    return lines


def main() -> int:
    try:
        lines = measure()
    except (psycopg.Error, RuntimeError) as error:
        print(f"ERROR   {type(error).__name__}: {error}")
        return 2
    for verdict, text in lines:
        print(f"{verdict:<7} {text}")
    # The last lines are what the CI publishes (ci/step.sh): the whole measure in one line.
    by_verdict: dict[str, list[str]] = {}
    for verdict, text in lines[1:]:
        by_verdict.setdefault(verdict, []).append(text.split(" ", 1)[0])
    summary = "; ".join(f"{v} {', '.join(n)}" for v, n in sorted(by_verdict.items()))
    print(f"RESUMEN {lines[0][1]}; {summary or 'ningún mutante'}")
    verdicts = {verdict for verdict, _ in lines}
    if "ERROR" in verdicts:
        return 2
    return 1 if "VIVO" in verdicts else 0


if __name__ == "__main__":
    sys.exit(main())
