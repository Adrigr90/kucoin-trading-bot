"""Nothing of the chain reads the real clock (``02`` §7.8.6, the second barrier).

Rules, as "HV<n> | what failed":
  HV1 a program takes the hour from its ``Reloj``, or its place is in the closed list;
  HV2 no statement of the product has an hour that is not replaced by its name;
  HV3 the connection of the harness sends none that has one, however it is written.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from psycopg import sql

from tests.unit.reproduccion.test_turnos import Hora, check
from tools.reproduccion.reloj import EPOCA, horas_de_verdad
from tools.reproduccion.turnos import HoraDeVerdad, Planificador

SRC = Path(__file__).resolve().parents[3] / "src" / "kbot"
# What the chain does not run: who records, keeps and copies, and the studies.
FUERA = {"archive", "backtest", "backup", "history", "ingest", "kucoin", "ops", "pc", "restore"}
FUERA |= {"upload"}
# Where the product reads the clock of the machine, and why it decides nothing of the chain.
LISTA = {
    "avisos/__main__.py envia": "the hour of a round of notices: nobody trades on it",
    "avisos/__main__.py recoge": "the hour of a round of notices: nobody trades on it",
    "avisos/telegram.py Telegram": "the wait between two requests to Telegram",
    "core/clock.py SystemClock.now": "the clock of the recorder",
    "core/systemd.py RelojReal.ahora": "the real one: what the harness replaces",
    "core/systemd.py RelojReal.tic": "the real one: what the harness replaces",
    "capa/cuenta.py en_cuenta": "the wait between two attempts, when another one has the account",
    "propietario.py _situacion": "for the owner to read: how long ago",
    "propietario.py _pendiente": "for the owner to read: what is still in time",
    "kraken/grabador.py GrabadorKraken.__init__": "the clock of the recorder of Kraken",
    "kraken/ws.py Conexion.__init__": "the clock of the recorder of Kraken",
    "sombra/captura.py Toma": "the hour of each question and the wait between two",
    "sombra/captura.py captura": "the hour of a toma: nothing of the bot reads it",
    "titulares/graba.py ronda": "the hour at which each headline is seen: nobody trades on it",
    "watchdog/registro.py Registro._tomado": "the wait for the file, which decides nothing",
    "watchdog/__main__.py _resumen": "the daily summary: of a timer, and not of the chain",
    "watchdog/__main__.py main": "what systemd notes when a unit fails",
}
HORAS = {
    "time": {"time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns",
             "sleep", "localtime", "gmtime", "ctime", "strftime", "clock_gettime"},
    "datetime": {"now", "utcnow", "today"},
    "date": {"today"},
}  # fmt: skip
SQL = re.compile(
    r"\bcurrent_(date|time|timestamp)\b|\blocaltime(stamp)?\b|\btimeofday\b|\bsearch_path\b"
    r"|\bpg_catalog\s*\.\s*\"?(now|\w+_timestamp)\b|'\s*(now|today|tomorrow|yesterday)\s*'",
    re.IGNORECASE,
)


def modules() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        name = path.relative_to(SRC).as_posix()
        if name.split("/")[0] not in FUERA:
            yield name, ast.parse(path.read_text(encoding="utf-8"))


def horas(tree: ast.AST, inside: str = "") -> Iterator[str]:
    """Where each hour of the machine is taken, by the function that has it."""
    for node in ast.iter_child_nodes(tree):
        where = inside
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            where = f"{inside}.{node.name}".lstrip(".")
        if isinstance(node, ast.Attribute):
            owner = node.value
            named = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "")
            if node.attr in HORAS.get(named, ()):
                yield where
        if isinstance(node, ast.ImportFrom) and node.module == "time":
            yield where or "import"
        yield from horas(node, where)


def textos(tree: ast.Module) -> Iterator[str]:
    """Its strings, but for those that are only documentation."""
    said = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in said:
            yield node.value


def test_who_reads_the_clock_of_the_machine() -> None:
    found = {f"{name} {where}" for name, tree in modules() for where in horas(tree)}
    check("HV1", found - LISTA.keys() == set(), f"without its Reloj: {found - LISTA.keys()}")
    check("HV1", LISTA.keys() - found == set(), f"they no longer do: {LISTA.keys() - found}")


def test_no_statement_has_another_hour() -> None:
    found = [(name, m[0]) for name, tree in modules() for t in textos(tree)
             if (m := SQL.search(t))]  # fmt: skip
    check("HV2", found == [], f"{found}")


HOURS = [
    "SELECT CURRENT_TIMESTAMP", "select current_date - 1", "SELECT LocalTime(3)",
    "SELECT pg_catalog.now()", 'SELECT "pg_catalog"."clock_timestamp"()', "SELECT timeofday()",
    "SELECT 'now'::timestamptz", "SELECT CAST(' Now ' AS timestamptz)", "SELECT date 'today'",
    "INSERT INTO t (at) SELECT %s WHERE at < pg_catalog.statement_timestamp()",
    "WITH a AS (SELECT current_timestamp(0)) SELECT %(x)s FROM a",
    "COPY (SELECT CURRENT_DATE) TO STDOUT", "SET search_path = pg_catalog",
    "SET LOCAL Search_Path TO x", "SELECT set_config('search_path', %s, true)",
    "RESET search_path", "RESET ALL", "DISCARD ALL", "SELECT 1; SELECT CURRENT_DATE",
]  # fmt: skip
FINE = [
    "SELECT now(), clock_timestamp(), transaction_timestamp(), statement_timestamp()",
    "SELECT %s, 7 %% 2, %(now)s, %(x)b", "SET LOCAL TimeZone = 'UTC'", "SELECT 'now it is'",
    "SELECT now FROM t", "COPY t (a) FROM STDIN", "SELECT CURRENT_USER, session_user",
]  # fmt: skip


@pytest.mark.parametrize("query", HOURS)
def test_what_the_harness_does_not_send(query: str) -> None:
    """It stops before the clock moves, and before anything reaches the base."""
    clock = Hora()
    cursor = Planificador(clock).cursor()  # type: ignore[arg-type]
    made = cursor.__new__(cursor)
    for given in (query, query.encode(), sql.SQL(query)):  # type: ignore[arg-type]
        for send in (made.execute, made.executemany, made.copy, made.stream):
            with pytest.raises(HoraDeVerdad):
                send(given, ())
    check("HV3", clock.ahora == EPOCA, "the clock moved")


@pytest.mark.parametrize("query", FINE)
def test_what_it_sends(query: str) -> None:
    text = re.sub(r"%\(\w+\)[sb]|%s", "$1", query).replace("%%", "%")
    check("HV3", horas_de_verdad(text) == [], f"{query}: {horas_de_verdad(text)}")
