"""Mutation testing of the feed of the simulator in PostgreSQL (02 §7.3; F5-E3b).

Each mutant changes what the ``0008`` installed in the database of the tests (one of its nine
functions, the pruning as the ``0010`` left it, or drops one of its triggers), runs
``tests/db/test_alimento.py`` with the plugin ``tools/mutantes_causas.py``, and puts back what it
changed, also when the run fails or is stopped; then it checks that every definition it touched is
the original again.

A run is classified as in ``tools/mutantes_resultados_db.py``, with the rules A of those tests:
a mutant is caught only when every cause of every failure is an ``AssertionError`` that names
rules A and the rule of the mutant is among them; caught by other rules only, it is
``OTRA_REGLA``; any other end measures nothing (``ERROR``, and the tool ends with 2). The run
without a mutant must be whole and pass, or nothing is measured and no database is touched.

It runs only against a database said to be the one of the tests: ``KBOT_TEST_DB=1`` and the
host given with ``--destino``; it never takes a host by default. Usage, in the CI after the
tests (never while other tests use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_alimento_db --destino /var/run/postgresql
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
MIGRATION = REPO / "migrations" / "versions" / "0008_alimento.sql"
PRUNING = REPO / "migrations" / "versions" / "0010_procesos.sql"
TESTS = "tests/db/test_alimento.py"
CHECK_FEED_ROW = "market.check_feed_row()"
CHECK_FEED_BATCH = "market.check_feed_batch()"
CHECK_FEED_COVERAGE = "market.check_feed_coverage()"
CHECK_FEED_REST_CHECK = "market.check_feed_rest_check()"
FEED_PREPARE = "market.feed_prepare_partitions()"
FEED_PRUNE_DAY = "market.feed_prune_day(date)"  # of the 0010, that replaced feed_drop_day
FEED_INTEREST_SET = "market.feed_interest_set(text, text, text, text, bool)"
FEED_HOLD_OPEN = "market.feed_hold_open(uuid, int8)"
FEED_HOLD_CLOSE = "market.feed_hold_close(uuid)"
FUNCTIONS = (
    CHECK_FEED_ROW,
    CHECK_FEED_BATCH,
    CHECK_FEED_COVERAGE,
    CHECK_FEED_REST_CHECK,
    FEED_PREPARE,
    FEED_PRUNE_DAY,
    FEED_INTEREST_SET,
    FEED_HOLD_OPEN,
    FEED_HOLD_CLOSE,
)
TABLES = (
    "feed_batches",
    "feed_trades",
    "feed_marks",
    "feed_books",
    "feed_proofs",
    "feed_disconnections",
    "feed_interest",
    "feed_coverage",
    "feed_holds",
    "feed_rest_checks",
)
BATCH_ROWS = (
    "feed_trades",
    "feed_marks",
    "feed_books",
    "feed_proofs",
    "feed_disconnections",
    "feed_coverage",
)
TRIGGERS = (
    *(f"{table}_solo_insercion" for table in TABLES),
    *(f"{table}_sin_vaciado" for table in TABLES),
    *(f"{table}_lote_abierto" for table in BATCH_ROWS),
    "feed_batches_cierre",
    "feed_coverage_respuesta",
    "feed_rest_checks_contraste",
)
RULES_A = re.compile(r"^(A\d+(?:, A\d+)*) \| (.*)")

# what the base looks like to the tool: the nine functions, and each trigger with its table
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
        "A01",
        "un lote que no cuenta sus filas",
        "A1",
        CHECK_FEED_BATCH,
        "        RAISE EXCEPTION 'market: the batch % does not count its rows', NEW.batch_id;",
        "        NULL;",
    ),
    Mutant(
        "A02",
        "una fila en o tras la marca del lote",
        "A1",
        CHECK_FEED_BATCH,
        "        RAISE EXCEPTION 'market: the batch % has a row at or after its mark',"
        " NEW.batch_id;",
        "        NULL;",
    ),
    Mutant(
        "A03",
        "una fila en un lote ya escrito",
        "A1",
        CHECK_FEED_ROW,
        "        RAISE EXCEPTION 'market: the batch % is already written', NEW.batch_id;",
        "        NULL;",
    ),
    Mutant(
        "A04",
        "el lote que vuelve atrás",
        "A1",
        CHECK_FEED_BATCH,
        "IF NOT FOUND OR NEW.hasta < v_previous THEN",
        "IF NOT FOUND THEN",
    ),
    Mutant(
        "A05",
        "lo perdido antes de la marca anterior",
        "A1",
        CHECK_FEED_BATCH,
        "IF NEW.lost_from IS NOT NULL AND NEW.lost_from < v_previous THEN",
        "IF false THEN",
    ),
    Mutant("A06", "sin el cierre del lote", "A1", drop=("feed_batches_cierre",)),
    Mutant(
        "A07", "sin el lote abierto de las operaciones", "A1", drop=("feed_trades_lote_abierto",)
    ),
    Mutant(
        "A08",
        "una segunda respuesta al alta",
        "A3",
        CHECK_FEED_COVERAGE,
        "    IF NEW.kind IN ('abierta', 'imposible') AND EXISTS (",
        "    IF false AND EXISTS (",
    ),
    Mutant(
        "A09",
        "la respuesta de otro instrumento",
        "A3",
        CHECK_FEED_COVERAGE,
        "          AND a.market = NEW.market AND a.symbol = NEW.symbol\n",
        "",
    ),
    Mutant(
        "A10",
        "el cierre de la cobertura sin la baja",
        "A3",
        CHECK_FEED_COVERAGE,
        "        ) AND EXISTS (SELECT 1 FROM market.feed_interest b"
        " WHERE b.alta = NEW.interest_id)\n",
        "        )\n",
    ),
    Mutant("A11", "sin la regla de la respuesta", "A3", drop=("feed_coverage_respuesta",)),
    Mutant(
        "A12",
        "el alta repetida",
        "A3",
        FEED_INTEREST_SET,
        "        IF v_open IS NOT NULL THEN\n            RETURN v_open;\n        END IF;\n",
        "",
    ),
    Mutant(
        "A13",
        "la baja sin alta sin error",
        "A3",
        FEED_INTEREST_SET,
        "        IF v_id IS NULL THEN\n            RAISE",
        "        IF false THEN\n            RAISE",
    ),
    Mutant(
        "A14",
        "la retención sin la respuesta abierta",
        "A4",
        FEED_HOLD_OPEN,
        "    IF NOT FOUND THEN\n        RAISE EXCEPTION 'market: the alta % has no open coverage'",
        "    IF false THEN\n        RAISE EXCEPTION 'market: the alta % has no open coverage'",
    ),
    Mutant(
        "A15",
        "la retención con el libro más reciente",
        "A4",
        FEED_HOLD_OPEN,
        "SELECT min(x.recibido) FROM (",
        "SELECT max(x.recibido) FROM (",
    ),
    Mutant(
        "A16",
        "la retención sin el mark",
        "A4",
        FEED_HOLD_OPEN,
        "            WHERE v_alta.market = 'FUTURES' AND m.symbol",
        "            WHERE false AND m.symbol",
    ),
    Mutant(
        "A17",
        "la retención sin la prueba de vida",
        "A4",
        FEED_HOLD_OPEN,
        "            WHERE p.market = v_alta.market AND p.segundo",
        "            WHERE false AND p.segundo",
    ),
    Mutant(
        "A18",
        "la retención sin la cobertura",
        "A4",
        FEED_HOLD_OPEN,
        "    v_desde := LEAST(\n        v_desde,\n",
        "    v_desde := LEAST(\n        NULL,\n",
    ),
    Mutant(
        "A19",
        "la retención repetida con otro interés",
        "A4",
        FEED_HOLD_OPEN,
        "        IF v_existing.interest_id IS DISTINCT FROM p_interest THEN",
        "        IF false THEN",
    ),
    Mutant(
        "A20",
        "el cierre de una retención que no existe",
        "A4",
        FEED_HOLD_CLOSE,
        "    IF NOT EXISTS (\n        SELECT 1 FROM market.feed_holds h"
        " WHERE h.hold_id = p_hold AND h.kind = 'abierta'\n    ) THEN",
        "    IF false THEN",
    ),
    Mutant(
        "A21",
        "un día de los 14 últimos podado",
        "A5",
        FEED_PRUNE_DAY,
        "IF p_day IS NULL OR p_day >= current_date - 14 THEN",
        "IF p_day IS NULL OR p_day >= current_date - 13 THEN",
    ),
    Mutant(
        "A22",
        "un día retenido podado",
        "A5",
        FEED_PRUNE_DAY,
        "    IF EXISTS (\n        SELECT 1\n        FROM market.feed_holds h",
        "    IF false AND EXISTS (\n        SELECT 1\n        FROM market.feed_holds h",
    ),
    Mutant(
        "A23",
        "la retención cerrada que sigue reteniendo",
        "A5",
        FEED_PRUNE_DAY,
        "              WHERE c.hold_id = h.hold_id AND c.kind = 'cerrada'",
        "              WHERE false",
    ),
    Mutant(
        "A24",
        "una tabla ajena podada",
        "A5",
        FEED_PRUNE_DAY,
        "            RAISE EXCEPTION 'market: % is not the expected partition', v_name;",
        "            NULL;",
    ),
    Mutant("A25", "las operaciones sin solo inserción", "A6", drop=("feed_trades_solo_insercion",)),
    Mutant("A26", "los lotes vaciables", "A6", drop=("feed_batches_sin_vaciado",)),
    Mutant(
        "A27",
        "las filas sin el cerrojo del escritor",
        "A1",
        CHECK_FEED_ROW,
        "    PERFORM pg_advisory_xact_lock(9313);\n",
        "",
    ),
    Mutant(
        "A28",
        "el lote publicado sin el cerrojo del escritor",
        "A1",
        CHECK_FEED_BATCH,
        "    PERFORM pg_advisory_xact_lock(9313);\n",
        "",
    ),
    Mutant(
        "A29",
        "la poda con una instantánea antigua",
        "A5",
        FEED_PRUNE_DAY,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
        "    IF false THEN",
    ),
    Mutant(
        "A30",
        "la retención en el instante de la llamada",
        "A4",
        FEED_HOLD_OPEN,
        "AND b.segundo <= v_alta.recorded_at AND b.recibido <= v_alta.recorded_at",
        "AND b.recibido <= clock_timestamp()",
    ),
    Mutant(
        "A31",
        "el alta con una instantánea antigua",
        "A3",
        FEED_INTEREST_SET,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
        "    IF false THEN",
    ),
    Mutant(
        "A32",
        "el cierre sin serializar",
        "A4",
        FEED_HOLD_CLOSE,
        "    PERFORM pg_advisory_xact_lock(9311);\n",
        "",
    ),
    Mutant(
        "A33",
        "las filas con una instantánea antigua",
        "A1",
        CHECK_FEED_ROW,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
        "    IF false THEN",
    ),
    Mutant(
        "A34",
        "la comprobación de otra vela",
        "A7",
        CHECK_FEED_REST_CHECK,
        "        RAISE EXCEPTION 'market: the check of % % % is not of its REST candle',\n"
        "            NEW.market, NEW.symbol, NEW.minute;",
        "        NULL;",
    ),
    Mutant(
        "A35",
        "la comprobación con otro lote de la vela",
        "A7",
        CHECK_FEED_REST_CHECK,
        "    IF v_vela IS DISTINCT FROM NEW.corte_vela\n",
        "    IF false\n",
    ),
    Mutant(
        "A36",
        "la comprobación con otro lote de la cobertura",
        "A7",
        CHECK_FEED_REST_CHECK,
        "        OR v_cobertura IS DISTINCT FROM NEW.corte_cobertura\n",
        "",
    ),
    Mutant(
        "A37",
        "la comprobación con otra huella",
        "A7",
        CHECK_FEED_REST_CHECK,
        "AND b.sha256 = NEW.corte_sha256",
        "AND true",
    ),
    Mutant(
        "A38", "sin el disparador de la comprobación", "A7", drop=("feed_rest_checks_contraste",)
    ),
    Mutant("A39", "la comprobación modificable", "A7", drop=("feed_rest_checks_solo_insercion",)),
    Mutant(
        "A40",
        "la retención con los libros de una sola profundidad",
        "A4",
        FEED_HOLD_OPEN,
        "(VALUES (5), (50))",
        "(VALUES (50))",
    ),
    Mutant(
        "A41",
        "la retención con el primer libro del último segundo",
        "A4",
        FEED_HOLD_OPEN,
        "ORDER BY b.segundo DESC, b.recibido DESC LIMIT 1",
        "ORDER BY b.segundo DESC, b.recibido LIMIT 1",
    ),
    Mutant(
        "A42",
        "la retención con una prueba de vida posterior al alta",
        "A4",
        FEED_HOLD_OPEN,
        "              AND p.recibido <= v_alta.recorded_at\n            ORDER BY p.segundo",
        "            ORDER BY p.segundo",
    ),
)


def _triggers(conn: Any) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        "SELECT t.tgname, c.relname, pg_get_triggerdef(t.oid) FROM pg_trigger t"
        " JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname = 'market' AND t.tgparentid = 0 AND t.tgname = ANY(%s)",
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
        conn.execute(f"DROP TRIGGER {name} ON market.{present[name][0]}")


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


def _run(destino: str, select: str = "") -> Run:
    """pytest on the tests of the feed, against ``destino``, with the plugin of the causes;
    ``select`` is pytest's ``-k``, empty for all of them."""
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
            [*PYTEST, "-p", base.PLUGIN, TESTS, *(["-k", select] if select else [])],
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


def _select(mutant: Mutant) -> str:
    """The tests a mutant runs: those of the check against the REST candle (A7) for its
    mutants, and the rest for the others. Each A7 test waits for its batches' seconds, and
    the whole file for each of the 39 mutants passed the job's 60 minutes (17 Dec 2026)."""
    return "test_a7_" if mutant.rule == "A7" else "not test_a7_"


def classify(run: Run, rule: str) -> base.Measure:
    """The classification of ``tools/mutantes_riesgo.py``, with the rules A."""
    saved = base.RULES
    base.RULES = RULES_A
    try:
        return base.classify(*run, rule, "fijas")
    finally:
        base.RULES = saved


def measure(
    destino: str,
    mutants: tuple[Mutant, ...] = MUTANTS,
    run: Callable[[str, str], Run] = _run,
    connect: Callable[[str], Any] = _connect,
) -> list[tuple[str, str]]:
    plain = classify(run(destino, ""), "A0")  # all of them; no failure is expected, so no rule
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
                found = classify(run(destino, _select(mutant)), mutant.rule)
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


def part(number: int, parts: int) -> tuple[Mutant, ...]:
    """The CI measures the campaign in parts at the same time, each on a database of its own."""
    return MUTANTS[number - 1 :: parts]


def _part(text: str) -> tuple[int, int]:
    number, parts = (int(piece) for piece in text.split("/"))
    if not 1 <= number <= parts:
        raise ValueError(text)
    return number, parts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--destino", default="", help="the host of the database of the tests")
    parser.add_argument(
        "--parte", type=_part, default=(1, 1), help="i/n: the i-th of n parts of the mutants"
    )
    args = parser.parse_args(argv)
    if os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    if not args.destino.strip():
        print("NO SE MIDE  falta --destino: no se toma ningún servidor por defecto")
        return 2
    print(f"destino: host={args.destino} base={DATABASE}")
    try:
        lines = measure(args.destino, part(*args.parte))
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
