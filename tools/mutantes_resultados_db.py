"""Mutation testing of the results of the simulator in PostgreSQL (02 §7.2.9; F5-E2b).

Each mutant changes what the ``0007`` installed in the database of the tests (one of its six
functions, or drops one of its triggers), runs ``tests/db/test_resultados.py`` with the
plugin ``tools/mutantes_causas.py``, and puts back what it changed, also when the run fails or
is stopped; then it checks that every definition it touched is the original again.

A run is classified as in ``tools/mutantes_ledger_db.py``, with the rules R of those tests: a
mutant is caught only when every cause of every failure is an ``AssertionError`` that names
rules R and the rule of the mutant is among them; caught by other rules only, it is
``OTRA_REGLA``; any other end measures nothing (``ERROR``, and the tool ends with 2). The run
without a mutant must be whole and pass, or nothing is measured and no database is touched.

It runs only against a database said to be the one of the tests: ``KBOT_TEST_DB=1`` and the
host given with ``--destino``; it never takes a host by default. Usage, in the CI after the
tests (never while other tests use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_resultados_db --destino /var/run/postgresql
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
from tools.mutantes_ledger_db import DATABASE, PYTEST, _connect, _function

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "migrations" / "versions" / "0007_resultados.sql"
TESTS = "tests/db/test_resultados.py"
CHECK_RESULT_EVENT = "trading.check_result_event()"
RECORD_RESULT = "trading.record_result(int8, jsonb)"
LINK_EVENTS = "trading.link_events(int8, uuid, text[])"
ADD_EVIDENCE = "trading.add_evidence(int8, uuid, int4, text, text, timestamptz)"
CLASSIFY_RESULT = "trading.classify_result(int8, uuid, int4, jsonb)"
APPLY_CORRECTION = "trading.apply_correction(int8, uuid, int4, int4, jsonb, jsonb)"
FUNCTIONS = (
    CHECK_RESULT_EVENT,
    RECORD_RESULT,
    LINK_EVENTS,
    ADD_EVIDENCE,
    CLASSIFY_RESULT,
    APPLY_CORRECTION,
)
TABLES = ("sim_results", "sim_evidence", "sim_result_events", "sim_classifications")
TRIGGERS = (
    *(f"{table}_solo_insercion" for table in TABLES),
    *(f"{table}_sin_vaciado" for table in TABLES),
    "sim_result_events_dueno",
)
RULES_R = re.compile(r"^((?:P?R|G|K?S)\d+(?:, (?:P?R|G|K?S)\d+)*) \| (.*)")

# what the base looks like to the tool: the six functions, and each trigger with its table
State = tuple[tuple[str, ...], dict[str, tuple[str, str]]]
Run = tuple[int, str, list[dict[str, Any]]]


@dataclass(frozen=True)
class Mutant:
    number: str
    name: str
    rule: str  # the rule R of the tests that must catch it
    function: str | None = None  # a function changed by one replacement,
    old: str = ""
    new: str = ""
    drop: tuple[str, ...] = ()  # or triggers dropped


MUTANTS = (
    Mutant(
        "R01",
        "el registro con otra petición aceptado",
        "R1",
        RECORD_RESULT,
        "            OR v_existing.request_sha256 IS DISTINCT FROM v_sha256\n",
        "",
    ),
    Mutant(
        "R02",
        "un evento de otra posición",
        "R2",
        CHECK_RESULT_EVENT,
        "        IF v_event.position_id IS DISTINCT FROM v_result.position_id THEN",
        "        IF false THEN",
    ),
    Mutant(
        "R03",
        "un resultado residual con cualquier evento",
        "R2",
        CHECK_RESULT_EVENT,
        "    ELSIF v_event.kind <> 'venta_polvo' OR v_event.position_id IS NOT NULL\n"
        "        OR v_event.asset IS DISTINCT FROM v_result.asset\n",
        "    ELSIF false\n",
    ),
    Mutant(
        "R04",
        "un evento de dos resultados",
        "R2",
        LINK_EVENTS,
        "            IF v_owner <> p_result THEN",
        "            IF false THEN",
    ),
    Mutant("R05", "sin el dueño de cada evento", "R2", drop=("sim_result_events_dueno",)),
    Mutant(
        "R06",
        "una revisión de la evidencia que no es la siguiente",
        "R3",
        ADD_EVIDENCE,
        "        IF p_revision IS DISTINCT FROM coalesce(v_last, 0) + 1 THEN",
        "        IF false THEN",
    ),
    Mutant(
        "R07",
        "una evidencia con otra huella",
        "R3",
        ADD_EVIDENCE,
        "    IF p_evidence_sha256 IS DISTINCT FROM encode(sha256(convert_to(p_evidence, 'UTF8')),"
        " 'hex')\n    THEN",
        "    IF false\n    THEN",
    ),
    Mutant(
        "R08",
        "la rama retenida que mejora",
        "R4",
        CLASSIFY_RESULT,
        "        IF v_branch_res <= v_prev.retained_branch_res THEN",
        "        IF true THEN",
    ),
    Mutant(
        "R09",
        "el estado retenido sin el anterior acotado",
        "R4",
        CLASSIFY_RESULT,
        "            WHEN v_state = 'acotada' OR v_prev.retained_state = 'acotada' THEN 'acotada'",
        "            WHEN v_state = 'acotada' THEN 'acotada'",
    ),
    Mutant(
        "R10",
        "una clasificación de una revisión anterior",
        "R4",
        CLASSIFY_RESULT,
        "    IF v_has_prev AND p_revision <= v_prev.revision THEN",
        "    IF false THEN",
    ),
    Mutant(
        "R11",
        "una corrección sobre una base vieja",
        "R5",
        APPLY_CORRECTION,
        "    IF p_base <> v_base OR p_revision <= p_base THEN",
        "    IF p_revision <= p_base THEN",
    ),
    Mutant(
        "R12",
        "el reintento de una corrección con otra petición",
        "R1",
        APPLY_CORRECTION,
        "        IF v_existing_sha256 IS DISTINCT FROM v_request THEN",
        "        IF false THEN",
    ),
    Mutant(
        "R13",
        "el registro en cualquier aislamiento",
        "R6",
        RECORD_RESULT,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN\n"
        "        RAISE EXCEPTION 'trading.record_result: only in READ COMMITTED';",
        "    IF false THEN\n"
        "        RAISE EXCEPTION 'trading.record_result: only in READ COMMITTED';",
    ),
    Mutant(
        "R14",
        "las clasificaciones que se pueden cambiar",
        "R7",
        drop=("sim_classifications_solo_insercion",),
    ),
    # F5E2B-01, F5E2B-02 and F5E2B-04 (the first round of the code).
    Mutant(
        "R15",
        "el reintento de la corrección sin la clasificación en su petición",
        "R1",
        APPLY_CORRECTION,
        "        'classification', p_classification\n    )::text",
        "        'classification', NULL::jsonb\n    )::text",
    ),
    Mutant(
        "R16",
        "el reintento de la corrección sin su base",
        "R1",
        APPLY_CORRECTION,
        "'event', p_event ->> 'request_sha256', 'base', p_base,",
        "'event', p_event ->> 'request_sha256', 'base', 0,",
    ),
    Mutant(
        "R17",
        "el reintento de la corrección sin su seq",
        "R1",
        APPLY_CORRECTION,
        "            'event_id', v_existing, 'seq', v_seq);",
        "            'event_id', v_existing);",
    ),
    Mutant(
        "R18",
        "el reintento de la evidencia sin su horizonte",
        "R1",
        ADD_EVIDENCE,
        "IF v_existing <> p_evidence_sha256 OR v_existing_until <> p_available_until THEN",
        "IF v_existing <> p_evidence_sha256 THEN",
    ),
    Mutant(
        "R19",
        "un rango con más de dos extremos",
        "R4",
        CLASSIFY_RESULT,
        "        IF jsonb_array_length(c -> 'range') <> 2\n",
        "        IF jsonb_array_length(c -> 'range') < 2\n",
    ),
    Mutant(
        "R20",
        "un importe no finito en la clasificación",
        "R4",
        CLASSIFY_RESULT,
        "    IF v_branch_res IN ('NaN', 'Infinity', '-Infinity') OR v_best IN",
        "    IF false AND v_branch_res IN ('NaN', 'Infinity', '-Infinity') OR false AND v_best IN",
    ),
)


def _triggers(conn: Any) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        "SELECT t.tgname, c.relname, pg_get_triggerdef(t.oid) FROM pg_trigger t"
        " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'trading' AND t.tgname = ANY(%s)",
        (list(TRIGGERS),),
    ).fetchall()
    return {str(name): (str(table), str(definition)) for name, table, definition in rows}


def _state(conn: Any) -> State:
    return tuple(_function(conn, name) for name in FUNCTIONS), _triggers(conn)


def _apply(conn: Any, mutant: Mutant) -> None:
    if mutant.function is not None:
        text = _function(conn, mutant.function)
        if text.count(mutant.old) != 1:
            raise RuntimeError(f"mutante {mutant.number}: el texto no aparece una sola vez")
        conn.execute(text.replace(mutant.old, mutant.new))
    present = _triggers(conn)
    for name in mutant.drop:
        conn.execute(f"DROP TRIGGER {name} ON trading.{present[name][0]}")


def _restore(conn: Any, original: State) -> None:
    functions, triggers = original
    for definition in functions:
        conn.execute(definition)
    present = _triggers(conn)
    for name, (_, definition) in triggers.items():
        if name not in present:
            conn.execute(definition)
    if _state(conn) != original:
        raise RuntimeError("la base no ha vuelto a su definición original")


def _run(destino: str) -> Run:
    """pytest on the tests of the results, against ``destino``, with the plugin of the
    causes."""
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
    """The classification of ``tools/mutantes_riesgo.py``, with the rules R, PR and G."""
    saved = base.RULES
    base.RULES = RULES_R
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
    plain = classify(run(destino), "R0")  # no failure is expected, so no rule
    if plain.outcome != "ESCAPA":
        detail = plain.detail or ", ".join(plain.rules)
        return [("ERROR", f"sin mutante: {plain.outcome}: {detail}")]
    lines = [("BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones")]
    with connect(destino) as conn:
        original = _state(conn)
        if set(original[1]) != set(TRIGGERS):
            return [("ERROR", f"faltan disparadores: {sorted(original[1])}")]
        for mutant in mutants:
            try:
                _apply(conn, mutant)
                found = classify(run(destino), mutant.rule)
            finally:
                _restore(conn, original)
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
