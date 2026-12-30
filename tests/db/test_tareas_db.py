"""What each thing of ``svc-risk`` and ``svc-broker`` does in PostgreSQL, with the role of each one
(02 §7.7.4 and §7.7.5; F5-E6a). Which goes first is of their loops (``tests/unit/procesos``).

The rules, as "PRn | what failed", are those of 02 §7.7.11: PR1 what a process begins with, PR2 the
start and the beat that counts, PR3 the watermark and PR10 the requests."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.capa import puente as puentes
from kbot.capa import riesgo as capa
from kbot.ledger.reconcile import Resultado
from kbot.procesos import tareas_riesgo
from kbot.procesos.comun import Sesion, abrir
from kbot.procesos.tareas_riesgo import TareasRiesgo
from kbot.puente.calendario import Calendario
from kbot.risk.quantize import to_record
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_ciclo_db import Mesa, broken
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check

pytestmark = pytest.mark.db

SEC = timedelta(seconds=1)
CALENDARIO = Calendario()


class Sala:
    """An account with the real cycle and its configuration, and the sessions of its services."""

    MESA: type[Mesa] = Mesa

    def __init__(self, admin: psycopg.Connection, connect: Connect, root: Path) -> None:
        self.stack, self.connect = ExitStack(), connect
        self.mesa = self.MESA(admin, self.stack.enter_context(connect("kbot_risk")), root)
        self.vigia = self.sesion("kbot_watchdog")
        self.tareas = self.nueva()

    @property
    def paper(self) -> int:
        return self.mesa.paper

    def sesion(self, role: str) -> Sesion:
        return self.stack.enter_context(abrir(lambda: self.connect(role), self.paper))

    def nueva(self, **changes: Any) -> TareasRiesgo:
        """Another session of svc-risk, once the one of before is over."""
        if (last := getattr(self, "tareas", None)) is not None:
            last.conn.close()
            time.sleep(0.2)
        for wait in range(50):
            try:
                sesion = self.sesion("kbot_risk")
                break
            except psycopg.errors.RaiseException:
                check("PR1", wait < 49, "the copy of before outlives its connection")
                time.sleep(0.1)
        base = replace(self.mesa.servicio(), run_id=sesion.run_id, arranque=False,
                       latido_watchdog=None, **changes)  # fmt: skip
        bridge = puentes.Servicio(
            self.paper, sesion.run_id, {}, lambda *_: None, CALENDARIO, 2 * SEC, 20 * SEC
        )
        self.tareas = TareasRiesgo(sesion, base, bridge)
        return self.tareas

    def starts(self) -> list[tuple[bool, dict[str, Any]]]:
        rows = self.mesa.conn.execute(
            "SELECT ready, checks FROM ops.startups WHERE run_id = %s ORDER BY seq",
            (self.tareas.sesion.run_id,),
        ).fetchall()
        return [(ready, {k: v for k, v in json.loads(text).items() if v}) for ready, text in rows]

    def beat(self) -> tuple[int, str]:
        """The last one of the watchdog: its number and its hour, as a record says it."""
        row = self.mesa.conn.execute(
            "SELECT number, beat_at FROM ops.heartbeats WHERE paper_account_id = %s"
            " AND service = 'svc-watchdog'",
            (self.paper,),
        ).fetchone()
        assert row is not None
        return int(row[0]), str(to_record(row[1]))

    def alerts(self, prefix: str) -> list[dict[str, Any]]:
        rows = self.mesa.conn.execute(
            "SELECT payload FROM ops.events WHERE dedupe_key LIKE %s ORDER BY seq",
            (f"proceso:svc-risk:{self.paper}:{prefix}%",),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]

    def last(self) -> dict[str, Any]:
        """The record of the last evaluation of the account."""
        return dict(json.loads(self.mesa.stored()[2]))

    def health(self) -> dict[str, Any]:
        text = call(
            self.mesa.conn,
            "SELECT snapshot FROM trading.risk_evaluations WHERE paper_account_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            self.paper,
        )
        return dict(json.loads(text)["health"])


@pytest.fixture
def sala(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Iterator[Sala]:
    found = Sala(admin, connect, tmp_path)
    with found.stack:
        yield found


def test_the_start_waits_for_a_beat_of_its_own_session(sala: Sala) -> None:
    """§7.7.3 and §7.7.4: by the order of the beats, whatever their hour."""
    sala.vigia.latir("sana")
    old = sala.nueva()
    check("PR2", not old.watchdog(), "a beat of before the session counts")
    check("PR2", not old.arrancar(), "a start without a beat of its session")
    check("PR2", not old.arrancar(), "a second start without it")
    accepted("PR2", "an evaluation meanwhile", old.evaluar)
    said = sala.health()
    check("PR2", said["watchdog_heartbeat_at"] is None and not said["reconciled"], f"{said}")
    sala.vigia.latir("sana")
    check("PR2", old.watchdog(), "its beat is not seen")
    check("PR2", old.arrancar(), f"the start is not complete: {sala.starts()}")
    number, at = sala.beat()
    expected = [
        (False, {"watchdog": ["sin latido de esta sesión"]}),
        (True, {"latido": {"numero": number, "at": at}}),
    ]
    sala.vigia.latir("sana")  # the base keeps only this one: the start says the one that it saw
    check("PR2", sala.beat()[0] == number + 1, "another beat")
    check("PR2", sala.starts() == expected, f"what is recorded: {sala.starts()}")
    accepted("PR2", "an evaluation after it", old.evaluar)
    said = sala.health()
    check("PR2", said["watchdog_heartbeat_at"] is not None and said["reconciled"], f"{said}")
    check("PR1", said["run_id"] == old.sesion.run_id, "the run of another session")

    fresh = sala.nueva()  # and nothing of it is worth for the next session
    check("PR2", not fresh.watchdog() and not fresh.completo, "the start of another session")
    accepted("PR2", "an evaluation of the next session", fresh.evaluar)
    said = sala.health()
    check("PR2", said["watchdog_heartbeat_at"] is None and not said["reconciled"], f"{said}")


def test_the_start_wants_the_beat_recent(sala: Sala) -> None:
    sala.vigia.latir("sana")
    sala.tareas.sesion.conn.execute("SELECT 1")
    sala.mesa.conn.execute(
        "UPDATE ops.heartbeats SET beat_at = beat_at - interval '61 seconds'"
        " WHERE paper_account_id = %s AND service = 'svc-watchdog'",
        (sala.paper,),
    )
    check("PR2", not sala.tareas.arrancar(), "a start with a beat of 61 seconds before")
    check("PR2", list(sala.starts()[-1][1]) == ["watchdog"], f"{sala.starts()}")


def otros_limites(sala: Sala, _: Any) -> TareasRiesgo:
    limits = sala.mesa.servicio().limites
    return sala.nueva(limites=limits.model_copy(update={"max_drawdown_pct": Decimal(9)}))


def otro_ledger(sala: Sala, _: Any) -> TareasRiesgo:
    found = sala.nueva()
    follower = found.memoria.seguidor
    result = Resultado(False, "e-1", None, "no es el asentado")
    found.memoria = capa.Memoria(replace(follower, resultado=result))
    return found


def vida_rota(sala: Sala, patch: pytest.MonkeyPatch) -> TareasRiesgo:
    patch.setattr(tareas_riesgo.vidas, "leer", broken)
    return sala.nueva()


def caducada(sala: Sala, _: Any) -> TareasRiesgo:
    """An authorized entry that expired: until the sweep, the start is not complete."""
    entry = sala.mesa.signal()
    sala.mesa.cover(entry)
    sala.mesa.evaluated()
    held = sala.mesa.decide(entry).intencion
    assert held is not None and held["reservation"] is not None
    conn = sala.mesa.conn
    conn.execute("SET session_replication_role = replica")
    conn.execute(
        "UPDATE trading.risk_reservations SET expires_at = clock_timestamp()"
        " WHERE reservation_id = %s",
        (held["reservation"]["reservation_id"],),
    )
    conn.execute("SET session_replication_role = origin")
    return sala.nueva()


def sin_conjunto(sala: Sala, _: Any) -> TareasRiesgo:
    return sala.nueva(propuesta=None, propuesta_invalida="no se lee")


def viejos(sala: Sala, _: Any) -> TareasRiesgo:
    """Neither a batch nor the watermark of the last second."""
    sala.mesa.set = sala.mesa.propose("corta", tau_exec_seconds=1)
    time.sleep(1.2)
    return sala.nueva()


FALLOS: dict[Callable[[Sala, Any], TareasRiesgo], tuple[str, int]] = {
    otros_limites: ("limites", 1),
    otro_ledger: ("ledger", 1),
    vida_rota: ("vidas", 1),
    caducada: ("reservas", 1),
    sin_conjunto: ("conjunto", 1),
    viejos: ("datos", 2),
}


@pytest.mark.parametrize("falla", FALLOS, ids=lambda f: f.__name__)
def test_what_the_start_asks_for(
    sala: Sala, monkeypatch: pytest.MonkeyPatch, falla: Callable[[Sala, Any], TareasRiesgo]
) -> None:
    """§7.7.4: each thing alone stops it, and it is said which one."""
    found = falla(sala, monkeypatch)
    sala.vigia.latir("sana")
    check("PR2", not found.arrancar() and not found.completo, f"a start with {falla.__name__}")
    ((ready, said),) = sala.starts()
    name, many = FALLOS[falla]
    check("PR2", not ready and list(said) == [name] and len(said[name]) == many, f"{said}")
    if falla is caducada:
        accepted("PR2", "the sweep", found.barrer)
        check("PR2", found.arrancar(), f"after the sweep: {sala.starts()}")


def test_the_requests_in_their_order_until_each_has_its_end(sala: Sala) -> None:
    """§7.7.4: the exits first and then the entries, the nearest deadline first."""
    mesa, tareas = sala.mesa, sala.tareas
    sala.vigia.latir("sana")
    check("PR2", tareas.arrancar(), f"{sala.starts()}")
    accepted("PR10", "the evaluation that adopts the set", tareas.evaluar)
    first = mesa.signal()
    mesa.cover(first)
    accepted("PR10", "its decision", lambda: tareas.decidir(tareas.solicitudes()[0]))
    check("PR10", list(tareas.solicitudes()) == [], "a decided one is asked again")
    position, _ = mesa.opens(first)
    mesa.supervised()

    late, soon = mesa.signal(window=300), mesa.signal(window=200)
    close = mesa.asks(mesa.close(position, "1"))
    asked = [r.intencion for r in tareas.solicitudes()]
    check("PR10", asked == [i["intent_id"] for i in (close, soon, late)], f"{asked}")
    exit_, entry, _ = tareas.solicitudes()
    check("PR10", exit_.plazo is None and not exit_.entrada, f"{exit_}")
    check("PR10", entry.plazo is not None and entry.entrada, f"{entry}")
    check("PR10", entry.par == ("FUTURES", mesa.symbol), f"{entry}")
    accepted("PR10", "an entry without its coverage", lambda: tareas.decidir(entry))
    check("PR10", len(tareas.solicitudes()) == 3, "an entry without its coverage has its end")
    accepted("PR10", "the exit", lambda: tareas.decidir(exit_))
    check("PR10", len(tareas.solicitudes()) == 2, "the exit goes on without its decision")


def test_an_entry_is_refused_once_its_deadline_passed(sala: Sala) -> None:
    entry = sala.mesa.signal(window=0.5)
    (request,) = sala.tareas.solicitudes()
    accepted("PR10", "an attempt", lambda: sala.tareas.decidir(request))
    time.sleep(0.6)
    accepted("PR10", "the one after its deadline", lambda: sala.tareas.decidir(request))
    found = sala.mesa.conn.execute(
        "SELECT reason FROM trading.intent_refusals WHERE intent_id = %s", (entry["intent_id"],)
    ).fetchone()
    check("PR10", found == ("sin_cobertura",), f"{found}")
    check("PR10", list(sala.tareas.solicitudes()) == [], "a refused one is asked again")


def test_the_audit_goes_on_where_it_got(sala: Sala) -> None:
    """One evaluation at a time. What it covered is recorded by the next evaluation, once."""
    tareas, conn = sala.tareas, sala.mesa.conn

    def kept() -> tuple[int, int, int]:
        said = sala.last()["capa"]["auditoria"]
        return said["desde"], said["hasta"], said["revisadas"]

    def seq() -> int:
        newest = "SELECT max(seq) FROM trading.risk_evaluations WHERE paper_account_id = %s"
        return int(call(conn, newest, sala.paper))

    def audits(found: TareasRiesgo) -> int:
        """How many parts, until there is nothing left."""
        for parts in range(1, 20):
            if not accepted("PR1", "a part of the audit", found.auditar):
                return parts
        raise AssertionError("PR1 | the audit has no end")

    accepted("PR1", "an evaluation", tareas.evaluar)
    sala.vigia.latir("sana")
    accepted("PR1", "one with another health", tareas.evaluar)
    check("PR1", tareas.arrancar(), f"{sala.starts()}")
    accepted("PR1", "one with the start complete", tareas.evaluar)
    stored = "SELECT count(*)::int FROM trading.risk_evaluations WHERE paper_account_id = %s"
    many = call(conn, f"{stored} AND snapshot IS NOT NULL", sala.paper)
    check("PR1", many == 3, f"{many} evaluations keep their snapshot, and not 3")
    check("PR1", audits(tareas) == 3, "three evaluations are not three parts")
    done, first = tareas.auditoria, seq()
    assert done is not None
    check("PR1", (done.desde, done.hasta, done.revisadas) == (0, first, 3), f"{done}")
    accepted("PR1", "the evaluation that records it", tareas.evaluar)
    check("PR1", kept() == (0, first, 3), f"{kept()}")
    accepted("PR1", "one more without any audit", tareas.evaluar)
    check("PR1", kept() == (first, first, 0), f"{kept()}")
    fresh = sala.nueva()  # another process goes on from the base
    accepted("PR1", "its first evaluation", fresh.evaluar)
    check("PR1", kept() == (first, first, 0), f"another process: {kept()}")
    audits(fresh)
    assert fresh.auditoria is not None
    found = fresh.auditoria.desde, fresh.auditoria.hasta
    check("PR1", found == (first, seq()), f"{fresh.auditoria}")


def test_a_difference_reaches_the_f4_and_is_not_told_again(sala: Sala) -> None:
    mesa, tareas = sala.mesa, sala.tareas
    accepted("PR1", "an evaluation", tareas.evaluar)
    conn = mesa.conn
    conn.execute("SET session_replication_role = replica")
    conn.execute(
        "UPDATE trading.risk_evaluations SET record_sha256 = repeat('0', 64)"
        " WHERE paper_account_id = %s",
        (sala.paper,),
    )
    conn.execute("SET session_replication_role = origin")
    check("PR1", not tareas.auditar(), "one evaluation is two")

    def told() -> int:
        return len(sala.last()["capa"]["motivos"]["auditoria"])

    accepted("PR1", "the evaluation that tells it", tareas.evaluar)
    check("PR1", told() == 1 and not sala.health()["invariants_ok"], "the F4 does not see it")
    accepted("PR1", "the next one", tareas.evaluar)
    check("PR1", told() == 0, "a difference is given twice")


def test_without_a_set_it_is_told_once_in_each_session(sala: Sala) -> None:
    found = sala.nueva(propuesta=None, propuesta_invalida="no se lee")
    for _ in range(3):
        check("PR2", accepted("PR2", "no evaluation", found.evaluar), "it is asked again at once")
    said = sala.alerts("sin_evaluar:")
    check("PR2", [s["detalle"] for s in said] == ["no se lee"], f"{said}")


def test_the_account_half_settled_is_evaluated_again(sala: Sala) -> None:
    mesa, tareas = sala.mesa, sala.tareas
    sala.vigia.latir("sana")
    check("PR2", tareas.arrancar(), f"{sala.starts()}")
    check("PR4", not tareas.medias() and tareas.evaluar(), "a quiet account is half settled")
    entry = mesa.signal()
    mesa.cover(entry)
    accepted("PR4", "its decision", lambda: tareas.decidir(tareas.solicitudes()[0]))
    mesa.opens(entry)
    check("PR4", tareas.medias() and not tareas.evaluar(), "with a lot just booked, it is whole")
    mesa.supervised()
    check("PR4", not tareas.medias() and tareas.evaluar(), "after the round, it is not whole")


def test_the_bridge_when_its_instant_comes(sala: Sala) -> None:
    """Too early it is told so, in its time it is made, and only once."""
    tareas = sala.tareas

    def now() -> datetime:
        return sala.mesa.now()

    e = CALENDARIO.nominal_desde(now() + 2 * SEC)
    check("PR10", accepted("PR10", "to prepare", lambda: tareas.preparar(e)) == 0, "it is missing")
    check("PR10", tareas.puente(e) == "pronto", "an evaluation before its instant")
    time.sleep(max(0.0, (e - now()).total_seconds()) + 0.05)
    check("PR10", tareas.puente(e) == "hecha", "an evaluation in its time")
    check("PR10", tareas.puente(e) == "perdida", "the same evaluation twice")
    tareas.perdidas(e)
    tareas.perdidas(e)
    said = sala.alerts("puente_perdido:")
    check("PR10", len(said) == 1 and said[0]["gravedad"] == "critica", f"{said}")


def test_an_account_that_cannot_be_read_is_not_looked_at_again(
    sala: Sala, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is recorded without a snapshot, and the next lap has its own."""
    accepted("PR4", "the evaluation that adopts the set", sala.tareas.evaluar)
    monkeypatch.setattr(capa.fotos.vidas, "leer", broken)
    check("PR4", accepted("PR4", "one more", sala.tareas.evaluar), "it is asked again at once")
    kept = sala.last()["evaluacion"]
    check("PR4", "una vida rota" in json.dumps(kept), f"{kept}")
