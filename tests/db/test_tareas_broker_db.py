"""What each thing of ``svc-broker`` does in PostgreSQL, with its role (02 §7.7.5; F5-E6a), and a
round of them with the loop. The step of a life is of ``test_broker_db.py``.

The rules, as "PRn | what failed", are those of 02 §7.7.11: PR1 the lives that go on, PR3 the
watermark and PR4 when the account is whole."""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import psycopg
import pytest

from kbot.capa import broker as capa_broker
from kbot.capa.alimento import corte
from kbot.capa.desmentidos import Llegado
from kbot.capa.riesgo import canonico
from kbot.procesos.broker import Bucle
from kbot.procesos.comun import Averias, RelojReal, Sesion, abrir, caducar
from kbot.procesos.tareas_broker import TareasBroker
from tests.db.test_alimento import after, batch_after, write
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_broker_db import MODELO, Mesa, Operativa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check

pytestmark = pytest.mark.db

SEC = timedelta(seconds=1)


def _then(first: Any, second: Any) -> Any:
    def both(*args: Any) -> Any:
        out = first(*args)
        second(*args)
        return out

    return both


class Turno:
    """svc-broker with a desk that has its lives, and what the others see of it."""

    def __init__(self, desk: Mesa, sesion: Sesion) -> None:
        self.desk, self.sesion, self.ahora = desk, sesion, RelojReal()
        self.vidas: dict[str, Operativa] = {}
        self.tareas = TareasBroker(
            sesion, capa_broker.Servicio(desk.paper, MODELO, self.arranque), 20 * SEC / 1000
        )
        self.averias = Averias(self.ahora, sesion.alertar, sesion.perdida)
        self.bucle = Bucle(self.tareas, self.ahora, self.averias, lambda _: None)

    def arranque(self, conn: Any, vida: Any, mean: Any, at: datetime) -> dict[str, Any]:
        return self.desk.target(vida.caso.posicion.id, "110")

    def nace(self) -> Operativa:
        """A life more, consumed and with the book of its entry."""
        life = Operativa(self.desk)
        self.vidas[life.reservation] = life
        return life

    def alimenta(self) -> None:
        for life in self.vidas.values():
            life.feed(**life.quiet)

    def ronda(self) -> None:
        self.alimenta()
        self.bucle.ronda()

    def medias(self) -> bool:
        return bool(call(self.desk.conn, "SELECT trading.is_half_settled(%s)", self.desk.paper))

    def marca(self) -> datetime | None:
        row = self.desk.conn.execute(
            "SELECT processed_until FROM trading.stop_watermarks WHERE paper_account_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            (self.desk.paper,),
        ).fetchone()
        return None if row is None else row[0]

    def estado(self) -> str:
        return str(
            call(
                self.desk.conn,
                "SELECT state FROM ops.heartbeats WHERE paper_account_id = %s"
                " AND service = 'svc-broker'",
                self.desk.paper,
            )
        )

    def paso_de(self, life: Operativa) -> tuple[int, datetime] | None:
        return self.desk.conn.execute(
            "SELECT batch_id, processed_until FROM trading.life_steps WHERE reservation_id = %s",
            (life.reservation,),
        ).fetchone()

    def alertas(self, prefix: str) -> list[dict[str, Any]]:
        rows = self.desk.conn.execute(
            "SELECT payload FROM ops.events WHERE dedupe_key LIKE %s ORDER BY seq",
            (f"proceso:svc-broker:{self.desk.paper}:{prefix}%",),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]


@pytest.fixture
def turno(admin: psycopg.Connection, connect: Connect) -> Iterator[Turno]:
    with connect("kbot_broker") as broker:
        desk = Mesa(admin, broker)
        with abrir(lambda: connect("kbot_broker"), desk.paper) as sesion:
            yield Turno(desk, sesion)


def test_a_round_leaves_the_account_whole_and_its_watermark(turno: Turno) -> None:
    """The mark is of the life that is farthest behind, and nobody else gives it."""
    check("PR4", turno.medias(), "the account of a session that has just begun is whole")
    if corte(turno.desk.conn, turno.desk.now()) is None:
        turno.ronda()
        check("PR4", turno.medias(), "whole, and the recorder has not written any batch")
    # whatever other tests have left: a round needs one
    batch = batch_after(turno.desk.conn, turno.desk.now())
    write(turno.desk.conn, batch)
    after(batch.hasta)
    turno.ronda()
    check("PR4", not turno.medias() and turno.estado() == "completa", "a round without any life")
    quiet, last = turno.marca(), corte(turno.desk.conn, turno.desk.now())
    assert last is not None
    check("PR3", quiet == last.hasta, f"with nothing open, the mark is of the batch: {quiet}")

    lives = [turno.nace(), turno.nace()]
    for _ in range(12):
        turno.ronda()
        if all(life.lots() for life in lives):
            break
    check("PR1", all(life.lots() for life in lives), "the two entries are not settled")
    turno.ronda()
    steps = [turno.paso_de(life) for life in lives]
    batches, untils = zip(*(s for s in steps if s is not None), strict=True)
    check("PR4", len(batches) == 2 and len(set(batches)) == 1, f"the same batch for all: {steps}")
    check("PR3", turno.marca() == min(untils), f"{turno.marca()}, and the steps {steps}")
    check("PR4", not turno.medias() and turno.estado() == "completa", "after a whole round")
    check("PR1", not turno.averias.dichas, f"{turno.averias.dichas}")


def test_a_round_looks_at_the_batch_that_it_began_with(turno: Turno) -> None:
    """What comes while it goes is of the next one: if not, no round would be whole."""
    life = turno.nace()
    for _ in range(12):
        turno.ronda()
        if life.lots():
            break
    turno.alimenta()
    plan = turno.tareas.plan()
    assert plan is not None
    check("PR4", plan.abiertas == (life.reservation,) and plan.medias, f"{plan}")
    turno.alimenta()
    accepted("PR4", "its step", lambda: turno.tareas.paso(life.reservation, plan.lote))
    step = turno.paso_de(life)
    check("PR4", step is not None and step[0] == plan.lote.lote, f"{step}, and the plan {plan}")
    check("PR4", turno.tareas.supervisar(plan.lote), "the round of its batch is not whole")


@pytest.mark.parametrize("again", [False, True])
def test_what_is_born_with_the_entry_is_of_the_next_step(turno: Turno, again: bool) -> None:
    """F5E6A-03: the first cut has the entry, and a trade that crosses its target. The step that
    books the entry was played without that target, so its round is not whole and the mark does
    not go past the crossing. The next step, also of another process, settles it once, and
    nothing says that it came late."""
    life = turno.nace()
    crossing = turno.desk.now()
    for price in ("100", "100", "111", "100", "100", "100", "100", "100"):
        life.feed(price, "100", ("99.9", "100"))
    turno.bucle.ronda()
    check("PR1", [lot[0] for lot in life.lots()] == ["entrada"], f"{life.lots()}")
    mark = turno.marca()
    check("PR3", mark is None or mark < crossing, f"the mark at {mark}, and its crossing after")
    check("PR4", turno.medias() and turno.estado() == "a_medias", "whole without its target")
    if again:
        turno.tareas = TareasBroker(turno.sesion, turno.tareas.servicio, 20 * SEC / 1000)
        turno.bucle = Bucle(turno.tareas, turno.ahora, turno.averias, lambda _: None)
    for _ in range(3):
        turno.ronda()
        check("PR1", [k[0] for k in life.lots()] == ["entrada", "objetivo"], f"{life.lots()}")
    check("PR4", not turno.medias() and turno.estado() == "completa", "after its target")
    late = (
        "SELECT count(*) FROM ops.halt_flags WHERE paper_account_id = %s AND kind = 'cruce_tardio'"
    )
    check("PR3", call(turno.desk.conn, late, turno.desk.paper) == 0, "a crossing that came late")
    check("PR1", not turno.averias.dichas, f"{turno.averias.dichas}")


def test_a_life_that_fails_does_not_stop_the_others(
    turno: Turno, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is told once, the others go on, and the watermark stops."""
    broken, good = turno.nace(), turno.nace()
    turno.ronda()
    mark, step = turno.marca(), capa_broker.dar

    def fails(conn: Any, at: Any, servicio: Any, seguidor: Any, vida: str, lote: Any) -> Any:
        if vida == broken.reservation:
            conn.execute("SELECT 1 / 0")
        return step(conn, at, servicio, seguidor, vida, lote)

    monkeypatch.setattr(capa_broker, "dar", fails)
    before = turno.paso_de(good)
    for _ in range(2):
        turno.ronda()
    after = turno.paso_de(good)
    assert before is not None and after is not None
    check("PR1", after[0] > before[0], "the good life does not go on")
    check("PR3", turno.marca() == mark, "the mark moves without one of them")
    check("PR4", turno.estado() == "a_medias", f"{turno.estado()}")
    said = turno.alertas("vida:")
    check("PR1", len(said) == 1 and said[0]["que"] == f"vida:{broken.reservation}", f"{said}")


def test_a_life_without_work_left_is_told_and_stops_the_watermark(turno: Turno) -> None:
    """Its stop is crossed, and booking it takes more than the limit."""
    life = turno.nace()
    small = replace(MODELO, b_trabajo=1)
    turno.tareas.servicio = replace(turno.tareas.servicio, modelo=small)
    for _ in range(12):
        turno.ronda()
        if life.lots():
            break
    turno.ronda()
    check("PR4", turno.estado() == "completa" and not turno.averias.dichas, "before the crossing")
    for _ in range(12):
        life.feed("94", "95", ("94", "94.1"))
        turno.bucle.ronda()
        if turno.averias.dichas:
            break
    said = turno.alertas("vida:")
    check("PR3", len(said) == 1 and said[0]["error"].startswith("Agotada"), f"{said}")
    check("PR3", turno.estado() == "a_medias", "the round of an exhausted life is whole")
    mark, step = turno.marca(), turno.paso_de(life)
    turno.ronda()  # it is not tried again so soon, and nothing else moves the mark
    check("PR3", turno.marca() == mark and turno.paso_de(life) == step, f"{turno.marca()}")


def test_an_order_that_is_not_settled_in_its_time_is_told_once(turno: Turno) -> None:
    """§7.5.9: ``ejecucion`` and ``L`` after it acted. Another session says nothing more."""
    turno.nace()
    slow = replace(MODELO, ejecucion=SEC / 10, L=SEC / 10)
    turno.tareas.servicio = replace(turno.tareas.servicio, modelo=slow)
    time.sleep(0.4)
    for _ in range(2):
        accepted("PR12", "the look", turno.tareas.sin_asentar)
    said = turno.alertas("orden_sin_asentar:")
    check("PR12", len(said) == 1 and said[0]["gravedad"] == "critica", f"{said}")
    turno.tareas.dichas.clear()
    accepted("PR12", "the look of another session", turno.tareas.sin_asentar)
    check("PR12", len(turno.alertas("orden_sin_asentar:")) == 1, "it is told twice")


def test_what_a_life_supposed_and_is_not_so_is_told_once(
    turno: Turno, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§7.6.6: with the step that saw it, or not at all. Another session says nothing more."""
    life, step = turno.nace(), capa_broker.dar
    found = [
        Llegado("index_5", life.born, Decimal("120"), False, Decimal("106.05")),
        Llegado("lista_sin_saltos", life.born, None, False),
    ]

    def sees(*args: Any) -> Any:
        return replace(step(*args), desmentidos=tuple(found), par=("FUTURES", life.symbol))

    def gives_a_step() -> None:
        turno.alimenta()
        plan = turno.tareas.plan()
        assert plan is not None
        turno.tareas.paso(life.reservation, plan.lote)

    def dies(*_: Any) -> None:
        raise RuntimeError("before its COMMIT")

    monkeypatch.setattr(capa_broker, "dar", sees)
    with monkeypatch.context() as undone:
        undone.setattr(turno.tareas, "_desmentidos", _then(turno.tareas._desmentidos, dies))
        with contextlib.suppress(RuntimeError):
            gives_a_step()
    check("R20", not turno.alertas("supuesto:"), "it is told, and the step was undone")
    for _ in range(2):
        accepted("R20", "a step", gives_a_step)
    said = turno.alertas("supuesto:")
    want = [
        {"gravedad": "aviso", "motivo": "supuesto_desmentido", "vida": life.reservation}
        | json.loads(canonico(x.dicho()))
        for x in found
    ]
    check("R20", said == want, f"{said}")
    turno.tareas.dichas.clear()
    accepted("R20", "a step of another session", gives_a_step)
    check("R20", len(turno.alertas("supuesto:")) == 2, "it is told twice")
    of = "SELECT DISTINCT market, symbol FROM ops.events WHERE dedupe_key LIKE '%%supuesto:' || %s"
    pairs = turno.desk.conn.execute(f"{of} || ':%%'", (life.reservation,)).fetchall()
    check("R20", pairs == [("FUTURES", life.symbol)], f"{pairs}")


def test_one_in_its_time_is_not_told(turno: Turno) -> None:
    turno.nace()
    slow = replace(MODELO, ejecucion=60 * SEC, L=60 * SEC)
    turno.tareas.servicio = replace(turno.tareas.servicio, modelo=slow)
    acts = "SELECT max(acts_at) FROM trading.sim_orders WHERE paper_account_id = %s"
    while call(turno.desk.conn, acts, turno.desk.paper) >= turno.desk.now():  # it has to act first
        time.sleep(0.05)
    accepted("PR12", "the look", turno.tareas.sin_asentar)
    check("PR12", not turno.alertas("orden_sin_asentar:"), "an order that has just acted")


def test_the_sweep_ends_what_expired_and_only_that(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """With the role of either service: the first one that comes does it, and the other nothing."""
    with connect("kbot_broker") as broker:
        desk = Mesa(admin, broker, ttl=1)
        entry = desk.entry()
        desk.ready(entry)
        desk.allowed(entry)
        held, _ = desk.reservation(entry)
        ends = "SELECT count(*)::int FROM trading.reservation_ends WHERE reservation_id = %s"
        accepted("PR1", "a sweep before its time", lambda: caducar(broker, desk.paper))
        check("PR1", call(admin, ends, held) == 0, "one that did not expire has its end")
        time.sleep(1.1)
        with connect("kbot_risk") as risk:
            accepted("PR1", "the sweep of svc-risk", lambda: caducar(risk, desk.paper))
        check("PR1", call(admin, ends, held) == 1, "one that expired goes on")
        accepted("PR1", "the sweep of svc-broker", lambda: caducar(broker, desk.paper))
        check("PR1", call(admin, ends, held) == 1, "it has two ends")
