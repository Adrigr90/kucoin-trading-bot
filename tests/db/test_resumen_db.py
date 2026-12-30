"""The daily summary (02 §7.7.9; F5-E6b) of real accounts, as systemd runs it: another process with
the role of the watchdog. What it says is compared with what PostgreSQL has, read apart. Its words
and what it does without something are of ``tests/unit/watchdog/test_resumen.py``.

The rule, as "PR14 | what failed", is of 02 §7.7.11."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.core.instancia import INSTANCE
from kbot.db.roles import DATABASE
from kbot.watchdog.registro import Registro
from kbot.watchdog.resumen import Resumen, redactar
from tests.db.test_actuaciones_db import Guardia
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import Desk, future_symbol
from tests.db.test_asiento_db import desk as desk
from tests.db.test_comisiones_db import FEES, OTHERS, una_captura
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check
from tests.db.test_riesgo_db import halt, opened

pytestmark = pytest.mark.db

REPO = Path(__file__).resolve().parents[2]
DAY = timedelta(days=1)
CLAIM = """
INSERT INTO ops.event_claims (event_id, attempt, run_id, claimed_at, lease_until)
VALUES (%s, 1, 'prueba', clock_timestamp(), clock_timestamp() + interval '1 minute')
"""
FAIL = "SELECT ops.fail_event(%s, 1, 'prueba')"


@pytest.fixture
def guardia(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Iterator[Guardia]:
    found = Guardia(admin, connect, tmp_path)
    with found.stack:
        yield found


@dataclass
class Dicho:
    """A summary that was made: how it ended, and each thing by its title."""

    salida: int
    datos: dict[str, list[str]]
    error: str


def resumen(root: Path, host: str, cuenta: int, dia: date) -> Dicho:
    registro, carpeta = root / "registro", root / "resumen"
    for folder in (registro, carpeta):
        folder.mkdir(exist_ok=True)
    if not any(registro.iterdir()):
        Registro(registro, lambda: datetime.now(UTC)).anotar("fallo", {"unidad": "svc-risk"})
    done = subprocess.run(
        [sys.executable, "-m", "kbot.watchdog", "--registro", str(registro), "resumen",
         "--cuenta", str(cuenta), "--dia", dia.isoformat(), "--carpeta", str(carpeta)],
        env=os.environ | {
            "KBOT_PROCESO_DSN": f"host={host} dbname={DATABASE} user=kbot_watchdog",
            "PYTHONPATH": str(REPO / "src"),
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True, encoding="utf-8", cwd=root,
    )  # fmt: skip
    text = (carpeta / f"{dia.isoformat()}.txt").read_text(encoding="utf-8")
    check("PR14", text == done.stdout, f"the file is not what the journal has: {done.stderr}")
    return Dicho(done.returncode, titulos(text), done.stderr)


def despues(root: Path, host: str, cuenta: int, dia: date) -> Dicho:
    """That of a day to come, as it will be when it ends: the program does not make it yet."""
    at = datetime(dia.year, dia.month, dia.day, tzinfo=UTC) + DAY
    with psycopg.connect(host=host, dbname=DATABASE, user="kbot_watchdog", autocommit=True) as conn:
        asked = Resumen(conn, cuenta, dia, root / "registro", lambda: timedelta(seconds=15), at)
        text, whole = redactar(asked)
    return Dicho(0 if whole else 1, titulos(text), "")


def titulos(text: str) -> dict[str, list[str]]:
    datos: dict[str, list[str]] = {}
    title = ""
    for line in text.splitlines()[1:]:
        if line.startswith("  "):
            datos[title].append(line.strip())
        else:
            title, _, first = line.partition(": ")
            datos[title] = [first]
    return datos


def contado(dicho: list[Dicho], title: str) -> int:
    """What is counted in all of those days."""
    return sum(int(one.datos[title][0].partition(";")[0]) for one in dicho)


def test_the_summary_says_what_the_account_has(
    guardia: Guardia, tmp_path: Path, pghost: str
) -> None:
    conn, paper = guardia.mesa.conn, guardia.paper
    began = datetime.now(UTC).date()
    check("PR14", guardia.actua(guardia.toca()) == "aplicada", "the watchdog stopped nothing")
    lost = guardia.pierde()  # and this waits for the owner, with its halt
    accepted("PR14", "an evaluation after it", guardia.evalua)
    for key, said in (("a", {"motivo": "cruce_tardio"}), ("b", {"bloqueo": "XBTUSDTM:ocupado"})):
        accepted("PR14", "an alert", lambda k=key, s=said: guardia.vigia.alertar(k, s))
    last = call(conn, "SELECT clock_timestamp()")
    accepted("PR14", "a capture", lambda: call(conn, FEES, Jsonb(una_captura(last))))
    time.sleep(1.1)  # what is said has no fractions
    other = una_captura(call(conn, "SELECT clock_timestamp()")) | {"source": "otra"}
    accepted("PR14", "of another", lambda: call(conn, OTHERS, Jsonb(other)))
    # of the day; if it ends meanwhile, what is counted is in two
    today = sorted({began, datetime.now(UTC).date()})
    made = [resumen(tmp_path, pghost, paper, day) for day in today]
    found = made[-1]
    check("PR14", all(one.salida == 0 for one in made), f"something is missing: {made}")

    at, _, _ = when = stored(guardia)
    value = Decimal(when[1]["valuation"]["e_market"])
    said = found.datos["Equity"][0].partition(f" {INSTANCE.currency}")[0]
    check("PR14", Decimal(said.replace(".", "").replace(",", ".")) == round(value, 2), f"{said}")
    check("PR14", f"(evaluado {at:%Y-%m-%d %H:%M:%S})" in found.datos["Estado"][0], f"{found}")
    lives = conn.execute(
        "SELECT market, symbol FROM trading.paper_positions WHERE paper_account_id = %s", (paper,)
    ).fetchall()
    ((market, symbol),) = lives
    held = found.datos["Posiciones"]
    check("PR14", held[0] == "1 abiertas" and held[1].startswith(f"{market} {symbol} "), f"{held}")
    halts = {line.partition(" ")[0] for line in found.datos["Paradas puestas"][1:]}
    raised = {
        kind for (kind,) in conn.execute(
            "SELECT DISTINCT kind FROM ops.halt_flags f WHERE paper_account_id = %s AND raised"
            " AND NOT EXISTS (SELECT 1 FROM ops.halt_flags g WHERE g.paper_account_id ="
            " f.paper_account_id AND g.kind = f.kind AND g.seq > f.seq)", (paper,)
        )
    }  # fmt: skip
    check("PR14", raised != set() and halts == raised | {"limite_diario"}, f"{halts}: {raised}")
    waits = found.datos["Espera al propietario"]
    conflict = f"actuaciones del watchdog en conflicto: 1 ({lost})"
    check("PR14", conflict in waits, f"{waits}")

    counted = "SELECT count(*) FROM trading.risk_evaluations WHERE paper_account_id = %s"
    evaluated = call(conn, f"{counted} AND kind = 'evaluar'", paper)
    check("PR14", contado(made, "Evaluaciones de la cuenta") == evaluated > 1, f"{evaluated}")
    alerts = call(
        conn,
        "SELECT count(*) FROM ops.events WHERE paper_account_id = %s AND kind = 'alerta'",
        paper,
    )
    check("PR14", contado(made, "Alertas del día") == alerts >= 2, f"{alerts}")
    kinds = {line for one in made for line in one.datos["Alertas del día"][1:]}
    expected = {
        "cruce_tardio: 1",
        "motivos de la evaluación: 1",
        "actuación del watchdog, aplicada: 1",
    }
    check("PR14", expected <= kinds, f"{kinds}")
    check("PR14", not any(kind.startswith("otra") for kind in kinds), f"{kinds}")
    check("PR14", found.datos["Mayor edad de la marca"][0].endswith(" s"), "without a mark")
    check(
        "PR14",
        found.datos["Comisiones"] == [f"última captura, {last.astimezone(UTC):%Y-%m-%d %H:%M:%S}"],
        f"{found.datos['Comisiones']}",
    )
    begun = dict(
        conn.execute(
            "SELECT service, count(*) FROM ops.sessions WHERE paper_account_id = %s GROUP BY 1",
            (paper,),
        ).fetchall()
    )
    starts: dict[str, int] = {}
    for one in made:
        for part in one.datos["Arranques y reconexiones"][0].split(", "):
            name, _, many = part.partition(" ")
            starts[name] = starts.get(name, 0) + int(many)
    check("PR14", {k: v for k, v in starts.items() if v} == begun, f"{starts}, and not {begun}")

    # nothing of these days is of another one
    before = resumen(tmp_path, pghost, paper, began - DAY)
    for other in (before, despues(tmp_path, pghost, paper, today[-1] + DAY)):
        for title in ("Evaluaciones de la cuenta", "Alertas del día"):
            check("PR14", contado([other], title) == 0, f"{title}: {other.datos[title]}")
        idle = "svc-risk 0, svc-broker 0, svc-watchdog 0"
        check("PR14", other.datos["Arranques y reconexiones"] == [idle], f"{other}")


def stored(guardia: Guardia) -> tuple[datetime, dict[str, Any], str]:
    row = guardia.mesa.conn.execute(
        "SELECT evaluated_at, record FROM trading.risk_evaluations WHERE paper_account_id = %s"
        " ORDER BY seq DESC LIMIT 1",
        (guardia.paper,),
    ).fetchone()
    assert row is not None
    return row[0].astimezone(UTC), json.loads(row[1])["evaluacion"], row[1]


def test_a_closed_position_is_not_there(desk: Desk, tmp_path: Path, pghost: str) -> None:
    symbols = [future_symbol() for _ in range(2)]
    _, gone = (desk.position(symbol) for symbol in symbols)
    desk.settle(desk.exit(desk.closing(gone, "3"), gone, 3, symbols[1]))
    held = resumen(tmp_path, pghost, desk.paper, datetime.now(UTC).date()).datos["Posiciones"]
    check("PR14", held[0] == "1 abiertas", f"with the closed one: {held}")
    check("PR14", held[1].startswith(f"FUTURES {symbols[0]} larga, desde "), f"{held}")


def test_what_has_ended_is_not_said(guardia: Guardia, tmp_path: Path, pghost: str) -> None:
    """The halts that were lifted, and what the owner has already seen."""
    conn, paper = guardia.mesa.conn, guardia.paper
    guardia.resuelve(guardia.pierde())
    for raised in (True, False):
        halt(conn, paper, "propietario", "pausa_propietario", raised)
    find = "SELECT event_id FROM ops.events WHERE paper_account_id = %s AND dedupe_key = %s"
    for name in ("nueva", "vista"):
        accepted("PR14", "an alert", lambda n=name: guardia.vigia.alertar(n, {"motivo": n}))
        event = call(conn, find, paper, f"proceso:svc-watchdog:{paper}:{name}")
        conn.execute(CLAIM, (event,))  # of this one, and not of what others left waiting
        accepted("PR14", "its end", lambda e=event: call(conn, FAIL, e))
        if name == "vista":
            call(conn, "SELECT ops.resolve_event(%s, 'visto')", event)
    today = datetime.now(UTC).date()
    found = resumen(tmp_path, pghost, paper, today).datos
    check("PR14", found["Paradas puestas"] == ["ninguna"], f"{found['Paradas puestas']}")
    failed = f"eventos fallidos: 1 (proceso:svc-watchdog:{paper}:nueva)"
    check("PR14", found["Espera al propietario"] == ["1 cosas", failed], f"{found}")
    halt(conn, paper, "propietario", "pausa_propietario", True)
    found = resumen(tmp_path, pghost, paper, today).datos
    many, why = found["Paradas puestas"]
    check("PR14", many == "1" and why.startswith("pausa_propietario desde "), f"{many}, {why}")
    expected = ["2 cosas", failed, "paradas: 1 (pausa_propietario)"]
    check("PR14", found["Espera al propietario"] == expected, f"{found}")


def test_of_an_account_that_nobody_evaluated_it_says_so(
    admin: psycopg.Connection, tmp_path: Path, pghost: str
) -> None:
    found = resumen(tmp_path, pghost, opened(admin), datetime.now(UTC).date())
    check("PR14", found.salida == 1, "a summary without its equity is not whole")
    nobody = ["no disponible (NoDisponible: nadie ha evaluado la cuenta todavía)"]
    check("PR14", found.datos["Equity"] == found.datos["Estado"] == nobody, f"{found}")
    empty = {
        "Posiciones": ["0 abiertas"],
        "Paradas puestas": ["ninguna"],
        "Espera al propietario": ["nada"],
        "Evaluaciones de la cuenta": ["0; ninguna antes"],
        "Evaluaciones del puente": ["ninguna todavía"],
        "Mayor edad de la marca": ["ninguna marca todavía"],
    }
    for title, said in empty.items():
        check("PR14", found.datos[title] == said, f"{title}: {found.datos[title]}")
