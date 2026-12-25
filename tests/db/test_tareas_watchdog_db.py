"""What each thing of ``svc-watchdog`` does in PostgreSQL, with its role (02 §7.7.6 and §7.7.7;
F5-E6b). Which goes first is of its loop (``tests/unit/procesos``), and what an action does is in
``test_actuaciones_db``.

The rules, as "PRn | what failed", are those of 02 §7.7.11."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.actuaciones import Vigia
from kbot.capa.mercado import VIGENCIA_COMISION
from kbot.capa.parametros import Irrecuperable
from kbot.ingest.comisiones import REINTENTO
from kbot.procesos import tareas_watchdog
from kbot.procesos.comun import Averias, RelojReal
from kbot.procesos.tareas_watchdog import TareasWatchdog
from kbot.procesos.watchdog import Bucle, Turno
from kbot.watchdog.cuaderno import Cuaderno
from kbot.watchdog.registro import Registro
from tests.db.test_actuaciones_db import Guardia
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_ciclo_db import broken
from tests.db.test_comisiones_db import FEES, OTHERS, una_captura
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check
from tests.db.test_tareas_db import Sala
from tests.unit.risk.support import LIMITS

pytestmark = pytest.mark.db

HORA, DAY = timedelta(hours=1), timedelta(days=1)


def tareas(sala: Sala) -> TareasWatchdog:
    sesion = sala.vigia
    return TareasWatchdog(sesion, Vigia(sala.paper, sesion.run_id, LIMITS, sala.mesa.approved))


@pytest.fixture
def sala(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Iterator[Sala]:
    found = Sala(admin, connect, tmp_path)
    with found.stack:
        yield found


@pytest.fixture
def guardia(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Iterator[Guardia]:
    found = Guardia(admin, connect, tmp_path)
    with found.stack:
        yield found


def told(sala: Sala) -> dict[str, dict[str, Any]]:
    """The alerts of the watchdog, by what comes after the account in their key."""
    prefix = f"proceso:svc-watchdog:{sala.paper}:"
    rows = sala.mesa.conn.execute(
        "SELECT dedupe_key, payload FROM ops.events WHERE starts_with(dedupe_key, %s)", (prefix,)
    ).fetchall()
    return {key.removeprefix(prefix): json.loads(said) for key, said in rows}


def test_a_new_account_has_nothing_to_look_at(sala: Sala) -> None:
    """Its beat is what the first evaluation of ``svc-risk`` waits for."""
    check("PR2", tareas(sala).observar() is None, "a breach without a state")
    sala.vigia.latir("sana")
    accepted("PR2", "the evaluation that adopts the set", sala.tareas.evaluar)
    check("PR2", tareas(sala).observar() is None, "a breach in a new account")


def test_the_set_is_read_once_and_its_loss_is_an_error(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks = tareas(guardia)

    def again() -> None:
        try:
            tasks.observar()
        except Irrecuperable as error:
            raise AssertionError(f"PR6 | the set is read again: {error}") from error

    tasks.observar()
    guardia.mesa.approve([])
    again()
    with pytest.raises(Irrecuperable):
        tareas(guardia).observar()  # another session has nothing in memory
    monkeypatch.setattr("kbot.capa.actuaciones.vigente", broken)
    again()


def test_what_is_stopped_is_told_once(guardia: Guardia, monkeypatch: pytest.MonkeyPatch) -> None:
    """``svc-risk`` beat once and ``svc-broker`` never did, in this session of the watchdog."""
    guardia.tareas.latir("sana")
    tasks = tareas(guardia)
    tasks.vigilar()
    check("PR6", told(guardia) == {}, f"with all of them just alive: {told(guardia)}")
    monkeypatch.setattr(tareas_watchdog, "PARADO", timedelta(0))
    tasks.vigilar()
    tasks.vigilar()
    found = told(guardia)
    batch = call(guardia.mesa.conn, "SELECT max(batch_id) FROM market.feed_batches")
    expected = {"servicio_parado:svc-risk:1", "servicio_parado:svc-broker:0", f"sin_lotes:{batch}"}
    check("PR6", set(found) == expected, f"{found}")
    risk = found["servicio_parado:svc-risk:1"]
    check("PR6", (risk["servicio"], risk["estado"]) == ("svc-risk", "sana"), f"{risk}")
    check("PR6", all(said["gravedad"] == "critica" for said in found.values()), f"{found}")
    guardia.tareas.latir("sana")  # and if it stops again, it is another one
    tasks.vigilar()
    check("PR6", set(told(guardia)) - expected == {"servicio_parado:svc-risk:2"}, "the next time")


def test_the_owner_knows_before_the_fees_run_out(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not every day at the hour of the capture, and with time to put it right (§7.7.9)."""
    limit = tareas_watchdog.SIN_CAPTURA
    check("PR13", limit >= DAY + 2 * REINTENTO, f"a day without trouble gives an alert: {limit}")
    check("PR13", limit <= VIGENCIA_COMISION - 10 * HORA, f"too late to put it right: {limit}")
    conn = guardia.mesa.conn
    last = call(conn, "SELECT clock_timestamp()")  # after those of any other test
    accepted("PR13", "a capture", lambda: call(conn, FEES, Jsonb(una_captura(last))))
    other = una_captura(call(conn, "SELECT clock_timestamp()")) | {"source": "otra"}
    accepted("PR13", "of another", lambda: call(conn, OTHERS, Jsonb(other)))
    tasks = tareas(guardia)
    monkeypatch.setattr(tareas_watchdog, "SIN_CAPTURA", HORA)
    tasks.vigilar()
    check("PR13", told(guardia) == {}, f"before its time: {told(guardia)}")
    monkeypatch.setattr(tareas_watchdog, "SIN_CAPTURA", timedelta(0))
    tasks.vigilar()
    tasks.vigilar()
    found = told(guardia)
    key = f"sin_comisiones:{last.astimezone(UTC).isoformat()}"
    check("PR13", set(found) == {key}, f"{found}")
    check("PR13", found[key]["motivo"] == "sin_comisiones", f"{found}")


def test_without_any_capture_it_waits_an_hour(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch
) -> None:
    none = tareas_watchdog.CAPTURA.replace("captura_diaria", "ninguna")
    monkeypatch.setattr(tareas_watchdog, "CAPTURA", none)
    tasks = tareas(guardia)
    tasks.vigilar()
    check("PR13", told(guardia) == {}, f"at once: {told(guardia)}")
    monkeypatch.setattr(tareas_watchdog, "PRIMERA_CAPTURA", timedelta(0))
    tasks.vigilar()
    check("PR13", set(told(guardia)) == {"sin_comisiones:nunca"}, f"{told(guardia)}")


def test_nobody_beat_while_the_base_was_down(guardia: Guardia) -> None:
    """An old beat of before the session says nothing yet."""
    guardia.tareas.latir("sana")
    guardia.mesa.conn.execute(
        "UPDATE ops.heartbeats SET beat_at = beat_at - interval '1 hour'"
        " WHERE paper_account_id = %s",
        (guardia.paper,),
    )
    tareas(guardia).vigilar()
    check("PR6", told(guardia) == {}, f"{told(guardia)}")


@pytest.mark.parametrize("seconds", [40, 60])
def test_a_minute_without_a_beat_is_a_stop(guardia: Guardia, seconds: int) -> None:
    guardia.tareas.latir("sana")
    guardia.mesa.conn.execute(
        "UPDATE ops.heartbeats SET beat_at = beat_at - %s WHERE paper_account_id = %s",
        (timedelta(seconds=seconds), guardia.paper),
    )
    tasks = tareas(guardia)
    long_ago = replace(tasks.sesion, inicio=tasks.sesion.inicio - timedelta(hours=1))
    replace(tasks, sesion=long_ago).vigilar()
    said = "servicio_parado:svc-risk:1" in told(guardia)
    check("PR6", said == (seconds == 60), f"{seconds} s after its last beat: {told(guardia)}")


def test_an_alert_that_cannot_be_delivered_leaves_the_others(guardia: Guardia) -> None:
    """The base refuses the first one of the claim. The others are delivered all the same."""
    tasks, conn = tareas(guardia), guardia.mesa.conn
    while tasks.alertas():  # those of other tests
        pass
    keys = [f"{name}-{uuid.uuid4().hex}" for name in "abc"]
    for name in keys:
        tasks.sesion.alertar(name, {"motivo": "prueba"})
    conn.execute(  # it is already there, so it cannot be put in the queue again
        "INSERT INTO ops.telegram_outbox (event_id, payload)"
        " SELECT e.event_id, e.payload FROM ops.events e WHERE e.dedupe_key LIKE %s",
        (f"%{keys[0]}",),
    )
    taken = accepted("PR5", "the others", tasks.alertas)
    found = [name for name in keys if any(key.endswith(name) for key in taken)]
    check("PR5", found == keys[1:], f"taken: {taken}")
    check("PR5", len(taken) == 2, f"taken: {taken}")
    conn.execute(  # nothing is left for the other tests
        "SELECT ops.finish_event(e.event_id, 1, 'completado', NULL) FROM ops.events e"
        " WHERE e.dedupe_key LIKE %s",
        (f"%{keys[0]}",),
    )


def test_the_loop_from_a_breach_to_its_beat(guardia: Guardia, tmp_path: Path) -> None:
    """With the real tasks: it sees, writes, waits for ``svc-risk``, and only then beats."""
    folder = tmp_path / "registro"
    folder.mkdir()
    tasks, signs = tareas(guardia), []
    loop = Bucle(
        Cuaderno(Registro(folder, guardia.mesa.now), guardia.paper), RelojReal(), signs.append
    )
    turn = Turno(loop, tasks, Averias(loop.reloj, guardia.vigia.alertar, guardia.vigia.perdida))

    def beats() -> int:
        return int(
            call(
                guardia.mesa.conn,
                "SELECT number FROM ops.heartbeats WHERE paper_account_id = %s"
                " AND service = 'svc-watchdog'",
                guardia.paper,
            )
        )

    before = beats()
    guardia.precio("60")
    guardia.mesa.supervised()
    turn.ronda()
    check("PR11", beats() == before, "a beat with a breach open")
    guardia.evalua()
    turn.casos()
    check("PR6", loop.cuaderno.casos == [], f"{loop.cuaderno.casos}")
    turn.ronda()
    check("PR11", beats() == before + 1, "no beat once it ended")
    kinds = [x.clase for x in loop.cuaderno.registro.lineas()]
    check("PR8", kinds == ["infraccion", "atendida"], f"{kinds}")
    turn.averias.alertar("prueba", {}, None)
    turn.alertas()
    check("PR5", signs == [], "its turn says that it is alive, and it is of its loop")
    keys = [x.datos["clave"] for x in loop.cuaderno.registro.lineas() if x.clase == "alerta"]
    check("PR5", bool(keys), "the alerts that it takes are not in the register")
    queued = {
        row[0]
        for row in guardia.mesa.conn.execute(
            "SELECT e.dedupe_key FROM ops.telegram_outbox o JOIN ops.events e USING (event_id)"
        ).fetchall()
    }
    check("PR5", set(keys) <= queued, f"told and not delivered: {set(keys) - queued}")
