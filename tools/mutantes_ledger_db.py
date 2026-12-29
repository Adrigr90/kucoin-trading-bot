"""Mutation testing of the ledger in PostgreSQL (02 §5.8.8; F5-E1b): the mutants 18, 21 and
23 of the design, 23 also by halves, and 36 to 39 of the first review of the code (F5E1B-01 to
F5E1B-03).

Each mutant changes what the ``0006`` installed in the database of the tests (a function or
its triggers) or a file of the adapter, runs ``tests/db/test_ledger.py`` with the plugin
``tools/mutantes_causas.py``, and puts back what it changed, also when the run fails or is
stopped; then it checks that every definition and file it touched is the original again.

A run is classified as in ``tools/mutantes_riesgo.py``, with the rules B of those tests
(F5E1B-04): it measures only when it is whole (closed by the plugin, every collected test
taken to its teardown, nothing omitted, not interrupted). A mutant is caught only when every
cause of every failure is an ``AssertionError`` that names rules B and the rule of the mutant
is among them; caught by other rules only, it is ``OTRA_REGLA``. Any other end measures
nothing: ``ERROR``, and the tool ends with 2. The run without a mutant must be whole and
pass, or nothing is measured and no database is touched.

It runs only against a database said to be the one of the tests (F5E1B-05): ``KBOT_TEST_DB=1``
and the host given with ``--destino``; without either it ends with 2 before it connects, and
it never takes a host by default. Usage, in the CI after the tests (never while other tests
use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_ledger_db --destino /var/run/postgresql
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from tools import mutantes_riesgo as base

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "migrations" / "versions" / "0006_ledger.sql"
ADAPTER = REPO / "src" / "kbot" / "ledger" / "db.py"
TESTS = "tests/db/test_ledger.py"
DATABASE = os.environ.get("KBOT_TEST_BASE", "kbot")  # as tests/db/conftest.py
POST_EVENT = "ledger.post_event(int8, jsonb)"
CHECK_GROUP = "ledger.check_group()"
GROUP_TRIGGERS = ("events_grupo", "journal_grupo", "postings_grupo", "closures_grupo")
PYTEST = (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly")
RULES_B = re.compile(r"^(B\d+(?:, B\d+)*) \| (.*)")

# what the base looks like to the tool: the two functions and the triggers of the group
State = tuple[str, str, dict[str, str]]
# what one pytest run gives: its exit status, its output and the lines of the plugin
Run = tuple[int, str, list[dict[str, Any]]]


@dataclass(frozen=True)
class Mutant:
    number: str
    name: str
    rule: str  # the rule B of the tests that must catch it
    function: str | None = None  # a function changed by one replacement,
    old: str = ""
    new: str = ""
    drop: tuple[str, ...] = ()  # or triggers dropped,
    file: Path | None = None  # or a file of the adapter changed by one replacement


MUTANTS = (
    Mutant(
        "18",
        "la huella ignorada en la idempotencia",
        "B1",
        POST_EVENT,
        "IF v_existing_sha256 IS DISTINCT FROM p_event ->> 'request_sha256' THEN",
        "IF false THEN",
    ),
    Mutant(
        "21",
        "el recuento del grupo ignorado al confirmar",
        "B2",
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
        "B2",
        drop=("postings_grupo", "closures_grupo"),
    ),
    Mutant("23a", "sin encolar desde los apuntes", "B2", drop=("postings_grupo",)),
    Mutant("23b", "sin encolar desde los cierres", "B2", drop=("closures_grupo",)),
    Mutant(
        "36",
        "el escritor en cualquier aislamiento",
        "B3",
        POST_EVENT,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN\n"
        "        RAISE EXCEPTION 'ledger.post_event: only in READ COMMITTED';",
        "    IF false THEN\n        RAISE EXCEPTION 'ledger.post_event: only in READ COMMITTED';",
    ),
    Mutant(
        "37",
        "la apertura solo ordenada, sin contarla",
        "B4",
        CHECK_GROUP,
        "    IF (\n"
        "        SELECT count(*) FROM ledger.journal k\n"
        "        WHERE k.paper_account_id = v_paper AND k.template = 'apertura'\n"
        "    ) > 1 OR EXISTS (",
        "    IF EXISTS (",
    ),
    Mutant(
        "38",
        "la apertura sin el capital de su cuenta",
        "B5",
        CHECK_GROUP,
        "          ) <> pa.capital\n",
        "          ) <> pa.capital AND false\n",
    ),
    Mutant(
        "39",
        "la reconciliación sin el capital de la cuenta",
        "B5",
        old="    return reconciliar_capital(capital, groups)\n",
        new="    return result\n",
        file=ADAPTER,
    ),
)


def _connect(destino: str) -> psycopg.Connection:
    return psycopg.connect(host=destino, dbname=DATABASE, user="postgres", autocommit=True)


def _function(conn: Any, signature: str) -> str:
    row = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()
    if row is None:
        raise RuntimeError(f"no existe {signature}")
    return str(row[0])


def _triggers(conn: Any) -> dict[str, str]:
    rows = conn.execute(
        "SELECT t.tgname, pg_get_triggerdef(t.oid) FROM pg_trigger t"
        " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'ledger' AND t.tgname = ANY(%s)",
        (list(GROUP_TRIGGERS),),
    ).fetchall()
    return {str(name): str(definition) for name, definition in rows}


def _state(conn: Any) -> State:
    return _function(conn, POST_EVENT), _function(conn, CHECK_GROUP), _triggers(conn)


def _apply(conn: Any, mutant: Mutant) -> None:
    if mutant.file is not None:
        text = mutant.file.read_text(encoding="utf-8")
        if text.count(mutant.old) != 1:
            raise RuntimeError(f"mutante {mutant.number}: el texto no aparece una sola vez")
        mutant.file.write_bytes(text.replace(mutant.old, mutant.new).encode("utf-8"))
    if mutant.function is not None:
        text = _function(conn, mutant.function)
        if text.count(mutant.old) != 1:
            raise RuntimeError(f"mutante {mutant.number}: el texto no aparece una sola vez")
        conn.execute(text.replace(mutant.old, mutant.new))
    for name in mutant.drop:
        conn.execute(f"DROP TRIGGER {name} ON ledger.{name.removesuffix('_grupo')}")


def _restore(conn: Any, original: State, files: dict[Path, bytes]) -> None:
    for path, data in files.items():
        if path.read_bytes() != data:
            path.write_bytes(data)
    post_event, check_group, triggers = original
    conn.execute(post_event)
    conn.execute(check_group)
    present = _triggers(conn)
    for name, definition in triggers.items():
        if name not in present:
            conn.execute(definition)
    if _state(conn) != original:
        raise RuntimeError("la base no ha vuelto a su definición original")
    if any(path.read_bytes() != data for path, data in files.items()):
        raise RuntimeError("un archivo no ha vuelto a su contenido original")


def _run(destino: str) -> Run:
    """pytest on the ledger tests, against ``destino``, with the plugin of the causes."""
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        KBOT_TEST_DB="1",
        KBOT_PGHOST=destino,
        KBOT_CAUSAS=name,
    )
    try:
        done = subprocess.run(
            [*PYTEST, "-p", base.PLUGIN, TESTS],
            cwd=REPO,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        return done.returncode, done.stdout, base.read_failures(written)
    finally:
        written.unlink(missing_ok=True)


def classify(run: Run, rule: str) -> base.Measure:
    """The classification of ``tools/mutantes_riesgo.py``, with the rules B."""
    saved = base.RULES
    base.RULES = RULES_B
    try:
        return base.classify(*run, rule, "fijas")
    finally:
        base.RULES = saved


def measure(
    destino: str,
    mutants: tuple[Mutant, ...] = MUTANTS,
    run: Callable[[str], Run] = _run,
    connect: Callable[[str], Any] = _connect,
) -> list[tuple[str, str]]:
    plain = classify(run(destino), "B0")  # no failure is expected, so no rule
    if plain.outcome != "ESCAPA":
        detail = plain.detail or ", ".join(plain.rules)
        return [("ERROR", f"sin mutante: {plain.outcome}: {detail}")]
    lines = [("BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones")]
    files = {m.file: m.file.read_bytes() for m in mutants if m.file is not None}
    with connect(destino) as conn:
        original = _state(conn)
        if set(original[2]) != set(GROUP_TRIGGERS):
            return [("ERROR", f"faltan disparadores del grupo: {sorted(original[2])}")]
        for mutant in mutants:
            try:
                _apply(conn, mutant)
                found = classify(run(destino), mutant.rule)
            finally:
                _restore(conn, original, files)
            label = f"{mutant.number} ({mutant.name}, {mutant.rule})"
            if found.outcome == "ESCAPA":
                lines.append(("VIVO", f"{label}: las pruebas pasan"))
            elif found.outcome in ("CAZADO", "OTRA_REGLA"):
                rules = ", ".join(found.rules)
                lines.append((found.outcome, f"{label}: {rules}, {found.detail}"))
            else:
                lines.append(("ERROR", f"{label}: {found.detail}"))
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--destino", default="", help="the host of the database of the tests")
    args = parser.parse_args(argv)
    # F5E1B-05: never a database that is not said to be the one of the tests
    if os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    if not args.destino.strip():
        print("NO SE MIDE  falta --destino: no se toma ningún servidor por defecto")
        return 2
    print(f"destino: host={args.destino} base={DATABASE}")
    try:
        lines = measure(args.destino)
    except (psycopg.Error, RuntimeError) as error:
        print(f"ERROR   {type(error).__name__}: {error}")
        return 2
    for verdict, text in lines:
        print(f"{verdict:<10} {text}")
    # The last line is what the CI publishes (ci/step.sh): the whole measure in one line.
    by_verdict: dict[str, list[str]] = {}
    for verdict, text in lines[1:]:
        by_verdict.setdefault(verdict, []).append(text.split(" ", 1)[0])
    summary = "; ".join(f"{v} {', '.join(n)}" for v, n in sorted(by_verdict.items()))
    print(f"RESUMEN {lines[0][1]}; {summary or 'ningún mutante'}")
    verdicts = {verdict for verdict, _ in lines}
    if "ERROR" in verdicts:
        return 2
    return 1 if verdicts & {"VIVO", "OTRA_REGLA"} else 0


if __name__ == "__main__":
    sys.exit(main())
