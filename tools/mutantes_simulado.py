"""Changed copies of what the migration ``0013`` adds (``02`` §7.8), over the PostgreSQL of the
tests: the opening of an account and the holds of its owner, the turns, and the journal of the
trades. Each one must be caught by a test of its group, by its rule.

It runs only against a database said to be the one of the tests: ``KBOT_TEST_DB=1`` and the host
given with ``--destino``. Usage, in the CI (never while other tests use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_simulado --destino /var/run/postgresql --grupo turnos
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from tools import mutantes_riesgo as base
from tools import mutantes_riesgo_db as db
from tools.mutantes_ledger_db import _connect, _function

MIGRATION: Final = Path(__file__).resolve().parents[1] / "migrations/versions/0013_simulado.sql"
RULES: Final = re.compile(r"^((?:SI|T|J)\d+(?:, (?:SI|T|J)\d+)*) \| (.*)")
TESTS: Final = {
    "simulado": "tests/db/test_simulado_db.py",
    "turnos": "tests/db/test_turnos_db.py",
    "diario": "tests/db/test_diario_db.py",
}
VIEW: Final = "trading.trade_journal"
OPEN: Final = "trading.open_account(text, numeric)"
KEEP: Final = "market.feed_keep(uuid, timestamptz)"
KEEP_END: Final = "market.feed_keep_end(uuid)"
NEXT: Final = "trading.next_turn()"
THIS: Final = "trading.this_turn()"
NOTE: Final = "trading.note_step()"
SUPERVISE: Final = "trading.supervise(int8, int8, timestamptz)"
PRUNING: Final = "    PERFORM pg_advisory_xact_lock(9311);\n"


@dataclass(frozen=True)
class M:
    number: str
    name: str
    rule: str
    what: str  # the function, or the view
    old: str  # found once
    new: str
    only: str = ""  # the tests of its group that run, as in -k


SIMULADO = (
    M("SM01", "la apertura no lleva la hora del turno", "SI1", OPEN,
      "to_char(v_at,", "to_char(v_at - interval '1 minute',", "library"),
    M("SM02", "el capital, con los ceros con que se pidió", "SI1", OPEN,
      "trim_scale(p_capital)::text", "p_capital::text", "library"),
    M("SM03", "la cuenta nace en marcha", "SI2", OPEN,
      "ops.write_halt(v_paper, 'pausa_propietario', true, 'cuenta recién abierta')",
      "true", "born_paused"),
    M("SM04", "pedirla otra vez la para", "SI2", OPEN,
      "        RETURN v_paper;\n    END IF;\n    INSERT",
      "        v_at := trading.lock_account(v_paper, 'propietario');\n"
      "        v_done := ops.write_halt(v_paper, 'pausa_propietario', true, 'otra vez');\n"
      "        RETURN v_paper;\n    END IF;\n    INSERT", "born_paused"),
    M("SM05", "con otro capital, la misma cuenta", "SI3", OPEN,
      "v_capital IS DISTINCT FROM p_capital", "false", "conflict"),
    M("SM06", "dos a la vez, sin turno", "SI3", OPEN,
      "    PERFORM pg_advisory_xact_lock(9315);", "", "two_at_once"),
    M("SM07", "se abre en otro aislamiento", "SI3", OPEN,
      "<> 'read committed'", "= 'x'", "read_committed"),
    M("SM08", "se conserva desde hace más de 14 días", "SI6", KEEP,
      "\n        OR p_desde < clock_timestamp() - interval '14 days'", "", "last_days"),
    M("SM09", "se conserva desde mañana", "SI6", KEEP,
      " OR p_desde > clock_timestamp()", "", "last_days"),
    M("SM10", "la misma retención, desde otra hora", "SI6", KEEP,
      " OR v_existing.desde <> p_desde", "", "last_days"),
    M("SM11", "la retención de una vida, como suya", "SI6", KEEP,
      "v_existing.interest_id IS NOT NULL OR ", "", "of_a_life"),
    M("SM12", "se conserva sin esperar a la poda", "SI5", KEEP, PRUNING, "", "waits"),
    M("SM13", "se suelta la retención de una vida", "SI5", KEEP_END,
      " AND h.interest_id IS NULL", "", "of_a_life"),
    M("SM14", "se suelta sin esperar a la poda", "SI5", KEEP_END, PRUNING, "", "ends_while"),
    M("SM15", "se suelta dos veces", "SI5", KEEP_END,
      "        RETURN false;\n", "        RETURN true;\n", "keeps_the_days"),
    M("SM16", "se conserva en otro aislamiento", "SI3", KEEP,
      "<> 'read committed'", "= 'x'", "read_committed"),
    M("SM17", "se suelta en otro aislamiento", "SI3", KEEP_END,
      "<> 'read committed'", "= 'x'", "read_committed"),
)  # fmt: skip
TURNOS = (
    M("TU01", "el número de la transacción", "T1", NEXT,
      "    RETURN v_turn;\nEND", "    RETURN v_mine::int8;\nEND", "order_is or any_history"),
    M("TU02", "un turno para dos transacciones", "T1", NEXT,
      " AND t.transaction = v_mine", "", "order_is or any_history"),
    M("TU03", "la segunda vez no lo dice", "T2", NEXT,
      "transaction = v_mine, told = false", "transaction = v_mine", "any_history"),
    M("TU04", "cada fila lo dice otra vez", "T2", THIS, " AND NOT t.told", "", "any_history"),
    M("TU05", "la hora de escribir, y no la del turno", "T2", THIS,
      "split_part(v_held, '|', 3)::timestamptz", "clock_timestamp()", "when_and_whose"),
    M("TU06", "no dice de qué sesión es", "T2", THIS,
      "nullif(current_setting('kbot.session.broker', true), '')", "NULL", "when_and_whose"),
    M("TU07", "sin tomar la cuenta, un número", "T5", NEXT,
      "        RETURN NULL;\n", "        RETURN 0;\n", "without_the_account"),
    M("TU08", "el segundo intento con un lote no se apunta", "T4", NOTE,
      "TG_OP = 'UPDATE' AND NOT NEW.settled", "TG_OP = 'UPDATE'", "attempt"),
    M("TU09", "un asiento, apuntado como paso", "T4", NOTE,
      "TG_OP = 'UPDATE' AND NOT NEW.settled", "false", "attempt"),
    M("TU10", "no dice que se quedó sin trabajo", "T4", NOTE,
      "NEW.processed_until, NEW.exhausted,", "NEW.processed_until, false,", "attempt"),
    M("TU11", "la supervisión, siempre completa", "T4", SUPERVISE,
      "'broker', p_batch, p_until, v_complete", "'broker', p_batch, p_until, true",
      "when_and_whose"),
    M("TU12", "la supervisión, con otra hora", "T4", SUPERVISE,
      "        v_at, p_paper_account, trading.next_turn()",
      "        v_end, p_paper_account, trading.next_turn()", "when_and_whose"),
)  # fmt: skip
DIARIO = (
    M("DI01", "también las salidas", "J1", VIEW, "WHERE i.kind = 'entrada';", ";",
      "to_close"),
    M("DI02", "lo que rechazó la capa, pendiente", "J1", VIEW,
      "        WHEN f.intent_id IS NOT NULL THEN 'rechazada_capa'\n", "", "asked"),
    M("DI03", "sin el motivo de la capa", "J1", VIEW,
      "coalesce(d.reason, f.reason)", "d.reason", "asked"),
    M("DI04", "sin la hora de la capa", "J1", VIEW,
      "coalesce(e.evaluated_at, f.refused_at)", "e.evaluated_at", "asked"),
    M("DI05", "el primer estado de la posición", "J1", VIEW,
      "x.position_id = r.position_id\n    ORDER BY x.seq DESC LIMIT 1\n) p",
      "x.position_id = r.position_id\n    ORDER BY x.seq LIMIT 1\n) p", "whole"),
    M("DI06", "el primer stop", "J1", VIEW,
      "x.position_id = r.position_id\n    ORDER BY x.seq DESC LIMIT 1\n) t",
      "x.position_id = r.position_id\n    ORDER BY x.seq LIMIT 1\n) t", "last_one"),
    M("DI07", "la entrada, como una salida más", "J1", VIEW,
      "\n        AND o.class <> 'entrada'", "", "whole"),
    M("DI08", "lo de todas las vidas de la cuenta", "J2", VIEW,
      " AND x.label_position_id = r.position_id", "", "whole"),
    M("DI09", "el funding, al revés", "J2", VIEW, "-booked.funding AS", "booked.funding AS",
      "whole"),
    M("DI10", "un total sin las comisiones", "J2", VIEW,
      "        coalesce(sum(x.amount), 0) AS total",
      "        coalesce(sum(x.amount) FILTER (WHERE a.kind <> 'fees'), 0) AS total", "whole"),
    M("DI11", "la primera clasificación", "J2", VIEW,
      "x.result_id = q.result_id\n    ORDER BY x.seq DESC LIMIT 1",
      "x.result_id = q.result_id\n    ORDER BY x.seq LIMIT 1", "corrected"),
    M("DI12", "la hora de la salida, en la de la sesión", "J1", VIEW,
      "x.economic_at AT TIME ZONE 'UTC'", "x.economic_at", "whole"),
    M("DI13", "los cobros de todas las vidas", "J2", VIEW,
      "    WHERE x.paper_account_id = r.paper_account_id AND x.position_id = r.position_id\n) paid",
      "    WHERE x.paper_account_id = r.paper_account_id\n) paid", "whole"),
    M("DI14", "el precio de entrada, sin pesar", "J1", VIEW,
      "            * (x.request ->> 'price')::numeric)\n", "            * 1)\n", "whole"),
)  # fmt: skip
GROUPS: Final = {"simulado": SIMULADO, "turnos": TURNOS, "diario": DIARIO}


def view() -> str:
    """The text of the view, as the migration gives it."""
    text = MIGRATION.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index(f"CREATE VIEW {VIEW} AS")
    return text[start : text.index(";\n", start) + 1].replace(
        "CREATE VIEW", "CREATE OR REPLACE VIEW"
    )


@contextmanager
def changed(conn: Any, mutant: M) -> Iterator[None]:
    def now() -> str:
        if mutant.what != VIEW:
            return str(_function(conn, mutant.what))
        return str(conn.execute(f"SELECT pg_get_viewdef('{VIEW}'::regclass)").fetchone()[0])

    before, text = now(), view() if mutant.what == VIEW else now()
    if text.count(mutant.old) != 1:
        raise RuntimeError(f"mutante {mutant.number}: su texto no aparece una sola vez")
    conn.execute(text.replace(mutant.old, mutant.new))
    try:
        yield
    finally:
        conn.execute(text)
        if now() != before:
            raise RuntimeError("la base no ha vuelto a su definición original")


def classify(run: db.Run, rule: str) -> base.Measure:
    """What a run says, with the rules of these tests: the pattern is read from its module."""
    saved = base.RULES
    base.RULES = RULES
    try:
        return base.classify(*run, rule, "fijas")
    finally:
        base.RULES = saved


def medir(destino: str, group: str, only: list[str]) -> Iterator[tuple[str, str]]:
    tests = TESTS[group]
    plain = classify(db._run(destino, tests=tests), "SI0")  # no failure is expected
    if plain.outcome != "ESCAPA":
        yield "ERROR", f"sin mutante: {plain.outcome}: {plain.detail or ', '.join(plain.rules)}"
        return
    yield "BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones"
    with _connect(destino) as conn:
        for mutant in GROUPS[group]:
            if only and mutant.number not in only:
                continue
            with changed(conn, mutant):
                found = classify(db._run(destino, mutant.only, tests), mutant.rule)
            label = f"{mutant.number} ({mutant.name}, {mutant.rule})"
            outcome = {"ESCAPA": "VIVO"}.get(found.outcome, found.outcome)
            yield outcome, f"{label}: {', '.join(found.rules)} {found.detail}"[:400]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--destino", required=True, help="the host of the database of the tests")
    parser.add_argument("--grupo", choices=sorted(GROUPS), required=True)
    parser.add_argument("--only", nargs="*", default=[], help="these mutants, by their number")
    args = parser.parse_args(argv)
    if os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    seen = []
    for verdict, text in medir(args.destino, args.grupo, args.only):
        print(f"{verdict:<10} {text}", flush=True)
        seen.append(verdict)
    if "ERROR" in seen:
        return 2
    return 0 if set(seen) <= {"BIEN", "CAZADO"} else 1


if __name__ == "__main__":
    sys.exit(main())
