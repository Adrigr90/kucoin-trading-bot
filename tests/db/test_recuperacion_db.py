"""The recovery (02 §7.7.1 and §7.7.5; F5-A8 and F5-A9): what ``svc-broker`` books after it was
stopped, with ``svc-risk`` in between, and both of them dying at any statement.

An account with two lives. While nobody books, one of them pays a funding that is more than the
daily limit, and the other one gets as much, from its own funding or from its target. Whatever is
booked first, and however many times it begins again, the account never was there: neither the
limit nor the peak may see the half of it.

The rules, as "PRn | what failed", are those of 02 §7.7.11: PR1, PR2 and PR4. What is expected is
of the prices of the test and never of what the layer says."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.capa import broker as capa_broker
from kbot.capa import puente as puentes
from kbot.capa.caso import Vida
from kbot.capa.parametros import Conjunto
from kbot.core.clock import to_rfc3339
from kbot.core.jcs import canonicalize
from kbot.procesos.broker import Bucle
from kbot.procesos.comun import Averias, ConexionPerdida, RelojReal, Sesion, abrir
from kbot.procesos.tareas_broker import TareasBroker
from kbot.procesos.tareas_riesgo import TareasRiesgo
from kbot.puente.calendario import Calendario
from kbot.risk.params import SideValues
from tests.db.conftest import BASE
from tests.db.test_alimento import after, second
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_broker_db import MODELO
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_ciclo_db import Mesa, calibrated, deep_book, market
from tests.db.test_componentes_db import Due
from tests.db.test_intenciones_db import LONG, Connect
from tests.db.test_mercado_db import Feed
from tests.db.test_resultados import call, check
from tests.unit.capa.test_captura import CONTRACT, capture
from tests.unit.capa.test_parametros import COMMIT, Carpeta, sha

pytestmark = pytest.mark.db

D = Decimal
SEC = timedelta(seconds=1)
MINUTO = timedelta(minutes=1)


class Fragil(psycopg.Connection[Any]):
    """A connection whose process dies at a statement: before it, or once it was done."""

    vida: int | None = None  # the statements that are left
    tras: bool = False

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        if self.vida is None:
            return super().execute(*args, **kwargs)
        self.vida -= 1
        if self.vida > 0:
            return super().execute(*args, **kwargs)
        if self.tras:
            super().execute(*args, **kwargs)
        self.close()
        raise psycopg.OperationalError("the process died")


class Dos(Mesa):
    """An account whose set has two contracts, each one with its whole market."""

    def __init__(self, admin: psycopg.Connection, service: psycopg.Connection, root: Path) -> None:
        self.otro = Feed(admin, l50=True)
        super().__init__(admin, service, root)
        self.ring = MINUTO
        market(self.otro)
        admin.execute(  # an observation has the fees of all the instruments
            "INSERT INTO trading.fee_observation_pairs (source, received_at, market, symbol,"
            " identity) SELECT f.source, f.received_at, f.market, %s, f.identity"
            " FROM trading.fee_observation_pairs f WHERE f.symbol = %s",
            (self.symbol, self.otro.symbol),
        )

    def propose(self, version: str, approved: bool = True, **changes: Any) -> Conjunto:
        folder = self.root / version
        folder.mkdir()
        files, both = Carpeta(folder), (self.symbol, self.otro.symbol)
        files.params = calibrated(
            self.symbol,
            version,
            b_d={s: SideValues(long=D("0.001"), short=D("0.001")) for s in both},
            g_1m=dict.fromkeys(both, D("0.002")),
            **changes,
        )
        files.files = capture(contracts=[CONTRACT | {"symbol": s} for s in both])
        for name, body in files.files.items():
            (files.capture / name).write_bytes(body)
        files.set.write_bytes(canonicalize(files.params.model_dump()))
        files.write_record()
        self.approvals.append(
            {
                "version": version,
                "huella": files.params.fingerprint(),
                "huella_registro": sha(files.record.read_bytes()),
                "dictamen": COMMIT,
            }
        )
        self.approve(self.approvals)
        return files.propose()

    def precios(self, uno: str, otro: str) -> None:
        for feed, price in ((self.feed, uno), (self.otro, otro)):
            deep_book(feed, str(D(price) - D("0.1")), price)

    def cobro(self, symbol: str, due: datetime, rate: str) -> None:
        """A funding of ``due``, that a long pays if its rate is positive."""
        self.announce(symbol, due, due - MINUTO)
        Due(self, symbol, due, rate=rate)

    def entrada(self, symbol: str) -> dict[str, Any]:
        entry = self.entry(symbol, family="tendencia", strategy_version="v",
                           created_at=to_rfc3339(self.now()))  # fmt: skip
        self.register(entry, LONG)
        return entry


class Dormido(RelojReal):
    """Without the waits of the loop: each round after the other."""

    def dormir(self, segundos: float) -> None:
        time.sleep(min(segundos, 0.02))


@dataclass
class Mundo:
    mesa: Dos
    connect: Connect
    stack: ExitStack[None]
    rng: random.Random
    host: str
    muertes: int = 0  # how many are left
    # of each evaluation: how many of the things of the outage it had, and whether it was whole
    vistas: list[tuple[int, bool]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.vigia = self.sesion("kbot_watchdog")
        self.riesgo = self.svc_risk()
        self.broker = self.svc_broker()

    def sesion(self, role: str, vida: int | None = None) -> Sesion:
        """Another session of a service, once the one of before is over."""
        for _ in range(100):
            conn = Fragil.connect(host=self.host, dbname=BASE, user=role)
            try:
                found = self.stack.enter_context(abrir(lambda c=conn: c, self.mesa.paper))
            except psycopg.errors.RaiseException:
                conn.close()
                time.sleep(0.05)
                continue
            conn.vida, conn.tras = vida, self.rng.random() < 0.5
            return found
        raise AssertionError(f"PR1 | the copy of {role} outlives its connection")

    def _vida(self) -> int | None:
        if self.muertes <= 0:
            return None
        self.muertes -= 1
        return self.rng.randint(1, 120)

    def svc_risk(self) -> TareasRiesgo:
        sesion = self.sesion("kbot_risk", self._vida())
        base = replace(self.mesa.servicio(), run_id=sesion.run_id, arranque=False,
                       latido_watchdog=None)  # fmt: skip
        bridge = puentes.Servicio(
            self.mesa.paper, sesion.run_id, {}, lambda *_: None, Calendario(), 2 * SEC, 20 * SEC
        )
        return TareasRiesgo(sesion, base, bridge)

    def svc_broker(self) -> TareasBroker:
        sesion = self.sesion("kbot_broker", self._vida())
        servicio = capa_broker.Servicio(self.mesa.paper, MODELO, self.arranque)
        return Entre(sesion, servicio, timedelta(milliseconds=20), mundo=self)

    def arranque(
        self, conn: psycopg.Connection, vida: Vida, mean: tuple[Decimal, Decimal], at: datetime
    ) -> dict[str, Any]:
        return self.mesa.target(vida.caso.posicion.id, "140")

    # what goes on

    def evalua(self) -> None:
        """svc-risk does something, and perhaps dies."""
        try:
            if self.riesgo.conn.closed:
                self.riesgo = self.svc_risk()
            if not self.riesgo.completo:
                self.vigia.latir("sana")
                self.riesgo.arrancar()
            booked = self.asentados()  # nobody else does anything meanwhile
            self.vistas.append((booked, self.riesgo.evaluar()))
        except psycopg.OperationalError:
            check("PR1", self.riesgo.conn.closed, "it lost its connection by itself")

    def ronda(self) -> str:
        """A round of svc-broker, and how it ended."""
        if self.broker.conn.closed:
            try:
                self.broker = self.svc_broker()
            except psycopg.OperationalError:
                return "muerto"
        clock = Dormido()
        averias = Averias(clock, self.broker.sesion.alertar, self.broker.sesion.perdida)
        loop = Bucle(self.broker, clock, averias, lambda _: None)
        try:
            loop.ronda()
            loop.consumir()
        except ConexionPerdida:
            return "muerto"
        check("PR1", not averias.dichas, f"something fails by itself: {averias.dichas}")
        return "a_medias" if self.riesgo_ve_medias() else "completa"

    def asentados(self) -> int:
        """How many of the things of the outage are booked: fundings and closed positions."""
        return int(
            call(
                self.mesa.conn,
                "SELECT (SELECT count(*) FROM trading.funding_bookings f"
                " JOIN trading.paper_positions p USING (position_id)"
                " WHERE p.paper_account_id = %s) + (SELECT count(*) FROM trading.position_states"
                " WHERE paper_account_id = %s AND status = 'cerrada')",
                self.mesa.paper,
                self.mesa.paper,
            )
        )

    def riesgo_ve_medias(self) -> bool:
        return bool(call(self.mesa.conn, "SELECT trading.is_half_settled(%s)", self.mesa.paper))

    # what the base has

    def estado(self) -> dict[str, Any]:
        text = call(
            self.mesa.conn,
            "SELECT state FROM trading.risk_states WHERE paper_account_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            self.mesa.paper,
        )
        return dict(json.loads(text))

    def lotes(self) -> list[tuple[str, str, Decimal]]:
        return [
            (symbol, kind, quantity)
            for symbol, kind, quantity in self.mesa.conn.execute(
                "SELECT p.symbol, o.class, sum(l.quantity) FROM trading.lots l"
                " JOIN trading.sim_orders o USING (order_id)"
                " JOIN trading.paper_positions p ON p.position_id = o.position_id"
                " WHERE o.paper_account_id = %s GROUP BY 1, 2 ORDER BY 2, 1",
                (self.mesa.paper,),
            ).fetchall()
        ]


@dataclass
class Entre(TareasBroker):
    """svc-broker, with svc-risk between two things of its round; always, if what it has just
    booked is one of the two of the outage."""

    mundo: Mundo | None = None

    def pendientes(self) -> Any:
        w = self.mundo
        assert w is not None
        if w.asentados() == 1:
            for _ in range(5):
                w.evalua()
                if not w.riesgo.conn.closed:
                    break
        elif w.rng.random() < 0.5:
            w.evalua()
        return super().pendientes()


@pytest.fixture
def mundo(
    admin: psycopg.Connection, connect: Connect, tmp_path: Path, pghost: str
) -> Iterator[Callable[[int], Mundo]]:
    with ExitStack() as stack:

        def new(seed: int) -> Mundo:
            root = tmp_path / str(seed)
            root.mkdir()
            service = stack.enter_context(connect("kbot_risk"))
            return Mundo(Dos(admin, service, root), connect, stack, random.Random(seed), pghost)

        yield new


def espera(what: str, done: Callable[[], bool], between: Callable[[], object], tope: int) -> None:
    for _ in range(tope):
        if done():
            return
        between()
    raise AssertionError(f"PR1 | {what} after {tope} rounds")


def abiertas(mundo: Mundo) -> Mapping[str, str]:
    """The last status of each position of the account, by its symbol."""
    rows = mundo.mesa.conn.execute(
        "SELECT DISTINCT ON (p.position_id) p.symbol, s.status FROM trading.paper_positions p"
        " JOIN trading.position_states s USING (position_id) WHERE p.paper_account_id = %s"
        " ORDER BY p.position_id, s.seq DESC",
        (mundo.mesa.paper,),
    ).fetchall()
    return dict(rows)


@pytest.mark.parametrize("por", ["cobros", "objetivo"])
@pytest.mark.parametrize("seed", range(3))
def test_what_an_outage_left_is_never_seen_by_halves(
    mundo: Callable[[int], Mundo], seed: int, por: str
) -> None:
    w = mundo(seed)
    mesa, both = w.mesa, (w.mesa.symbol, w.mesa.otro.symbol)
    w.evalua()
    entries = [mesa.entrada(symbol) for symbol in both]
    mesa.cover(*entries)
    after(call(mesa.conn, "SELECT max(hasta) FROM market.feed_batches"))
    w.ronda()
    for request in w.riesgo.solicitudes():
        w.riesgo.decidir(request)
    check("PR2", not w.riesgo.solicitudes(), "the entries are not decided")

    def quieto() -> None:
        mesa.precios("100", "100")
        w.ronda()

    espera("both are not open", lambda: list(abiertas(w).values()) == ["abierta"] * 2, quieto, 20)
    espera("the account is not whole", lambda: not w.riesgo_ve_medias(), quieto, 5)
    w.evalua()
    before = w.estado()
    check("PR4", before["daily_limit_until"] is None, "the limit is reached before anything")

    # nobody books while one of them pays a funding, and the other one gets as much
    w.broker.conn.close()
    pays, gets = w.rng.sample(both, 2)
    due = second(mesa.now()) + 2 * SEC
    mesa.cobro(pays, due, "0.4")
    if por == "objetivo":
        up = ("140.5", "100") if gets == mesa.symbol else ("100", "140.5")
        mesa.precios(*up)
        mesa.precios("100", "100")
    else:
        mesa.cobro(gets, due, "-0.4")
    after(due + 2.5 * SEC)
    mesa.precios("100", "100")
    w.muertes = w.rng.randint(1, 5)
    if w.rng.random() < 0.5:
        w.riesgo.conn.close()

    def recupera() -> None:
        if w.ronda() == "a_medias":
            mesa.precios("100", "100")

    espera(
        "what the outage left is not booked",
        lambda: w.asentados() == 2 and not w.riesgo_ve_medias(),
        recupera,
        40,
    )
    w.muertes = 0
    w.riesgo.conn.vida = None  # nor does the one that is still alive die any more
    espera("svc-risk does not come back", lambda: not w.riesgo.conn.closed, w.evalua, 5)
    w.evalua()

    then = w.estado()
    check("PR4", then["daily_limit_until"] is None, "the limit saw the loss alone")
    check("PR4", then["halt_dd_since"] is None and then["general_stop_since"] is None, f"{then}")
    check("PR4", then["peak_exact"] == before["peak_exact"], "the peak saw the gain alone")
    check("PR4", then["e0_exact"] == before["e0_exact"], "E0 moved")
    check("PR4", (1, False) in w.vistas, f"nobody looked between the two: {w.vistas}")
    check("PR4", (1, True) not in w.vistas, f"one of the two, as whole: {w.vistas}")
    check("PR4", w.vistas[-1] == (2, True), f"the last one: {w.vistas}")
    check("PR1", len(w.lotes()) == (3 if por == "objetivo" else 2), f"the lots: {w.lotes()}")
