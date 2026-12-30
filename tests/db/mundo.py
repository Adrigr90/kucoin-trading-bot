"""A short history of a paper account, honest from its opening on: the loops of the services, each
one with its role, over a base with a simulated clock (02 §7.8.6). Nobody writes an hour or a row
of another: the recorder is a synthetic market, a batch each second, and svc-strategy writes the
signals that the test says.

It is what the repeater of the transitions is proved with."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any, Final

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot import propietario
from kbot.capa import broker
from kbot.core.instancia import INSTANCE
from kbot.core.jcs import canonicalize
from kbot.db.roles import OWNER
from kbot.ingest.alimento_db import escribir_comprobacion, leer_comprobacion, por_contrastar
from kbot.market.reglas import KRAKEN, KUCOIN
from kbot.procesos import watchdog
from kbot.procesos.__main__ import con_registro, servir_broker, servir_riesgo, servir_watchdog
from kbot.procesos.comun import Sesion, abrir, mantener
from kbot.procesos.configuracion import Configuracion, leer
from kbot.propietario import Consola
from kbot.risk.params import SideValues
from kbot.sim.trabajo import SinTrabajo
from kbot.strategies.ficha import Ficha
from kbot.strategies.rules import Signal
from kbot.watchdog.cuaderno import Cuaderno
from kbot.watchdog.registro import Registro
from tests.db.test_alimento import Batch, proof, second, write
from tests.db.test_mercado_db import Plaza, millis
from tests.db.test_puente_db import SENAL
from tests.unit.capa.test_captura import CONTRACT, capture
from tests.unit.capa.test_parametros import Carpeta
from tests.unit.puente.test_gestion import Gestora
from tests.unit.risk.support import params
from tools.reproduccion.reloj import EPOCA, RelojBase, particiones
from tools.reproduccion.turnos import Planificador, Programa

REPO: Final = Path(__file__).resolve().parents[2]
# the state of a minute, that of its candle and its series: what the bridge reads
CON_VELA: Final = ("datos", "cerrada_cruzada", "last")
SIN_VELA: Final = ("sin_operaciones_probable", "ausencia_sin_trades_probable", None)
REGLAS: Final = KRAKEN if INSTANCE.name == KRAKEN.exchange else KUCOIN
# The day of the UTC begins with it: the reference of the losses of a day is taken in its first ten
# minutes, and without it there is no entry (§6.10.3).
T0: Final = datetime(2025, 3, 4, tzinfo=UTC)
S, MIN, HORA = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
FUENTE: Final = "captura_diaria"
VERSION: Final = "v"  # of the risk, of whatever commit
NOMBRE: Final = "mundo-1"
OTRO_COMMIT: Final = "b" * 40  # of a strategy whose version svc-risk does not know yet
SIN_RESPUESTA: Final = """
SELECT a.interest_id, a.market, a.symbol, b.interest_id IS NOT NULL,
       EXISTS (SELECT 1 FROM market.feed_coverage o
               WHERE o.interest_id = a.interest_id AND o.kind = 'abierta')
FROM market.feed_interest a
LEFT JOIN market.feed_interest b ON b.alta = a.interest_id
WHERE a.kind = 'alta' AND NOT EXISTS (
    SELECT 1 FROM market.feed_coverage c WHERE c.interest_id = a.interest_id
      AND c.kind = CASE WHEN b.interest_id IS NULL THEN 'abierta' ELSE 'cerrada' END
)
ORDER BY 1
"""
type Connect = Callable[..., psycopg.Connection]


def nanos(at: datetime) -> int:
    return (at - EPOCA) // timedelta(microseconds=1) * 1000


@dataclass(frozen=True)
class Rara:
    """A trade that is not as the others: it arrives ``atraso`` seconds after its time, or it is one
    that had already come, again with this other price."""

    contrato: int
    minuto: float  # when it arrives
    precio: str
    atraso: float = 0
    repetida: bool = False


@dataclass
class Contrato:
    """A contract, with its ask since each minute of the history. In the minutes ``callados`` it has
    no trades."""

    plaza: Plaza
    asks: Mapping[float, str]
    callados: frozenset[int] = frozenset()
    raras: list[Rara] = field(default_factory=list)
    sequence: int = 10
    hechas: list[tuple[datetime, int, D]] = field(default_factory=list)  # its trades, once each

    @property
    def symbol(self) -> str:
        return self.plaza.symbol

    def ask(self, at: datetime) -> D:
        """The first one is also that of everything before the history."""
        said = sorted(self.asks.items())
        return D([p for m, p in said if m == said[0][0] or T0 + m * MIN <= at][-1])

    def operaciones(self, t: datetime) -> Iterator[tuple[datetime, int, D]]:
        """What arrives in the second of ``t``: when it was, its sequence and its price."""
        if (t - T0) // MIN not in self.callados:
            self.hechas.append((t, self.sequence, self.ask(t)))
            yield self.hechas[-1]
        for rara in [x for x in self.raras if T0 + x.minuto * MIN <= t]:
            self.raras.remove(rara)
            if rara.repetida:
                at, number, _ = self.hechas[-2]
                yield at + timedelta(microseconds=1), number, D(rara.precio)
            else:  # after those of its time, which go ten by ten
                number = self.sequence - 10 * round(rara.atraso) + 5
                self.hechas.append((t - rara.atraso * S, number, D(rara.precio)))
                yield self.hechas[-1]

    def del_minuto(self, minute: datetime) -> list[tuple[datetime, int, D]]:
        return sorted(x for x in self.hechas if minute <= x[0] < minute + MIN)


@dataclass
class Grabador:
    """The synthetic recorder: the batch of each second, 200 ms after it, and the candle of each
    minute, 2 s after it, with its check. While it is stuck (``parones``) it writes nothing, and
    then everything at once, in a batch."""

    conn: psycopg.Connection
    contratos: list[Contrato]
    parones: list[tuple[float, float]] = field(default_factory=list)
    desde: datetime = EPOCA  # since when it writes
    cierres: dict[str, D] = field(default_factory=dict)  # that of the last candle of each contract

    def __call__(self, programa: Programa) -> None:
        since = self.desde = second(programa.ahora())
        while True:
            hasta = second(programa.ahora()) + S
            programa.hasta(hasta + 0.2 * S)
            if any(a <= (hasta - T0) / MIN < b for a, b in self.parones):
                continue
            self.lote(since, hasta)
            for n in range(round((hasta - since) / S)):
                if (since + n * S).second % 10 == 0:
                    self.libros(since + (n - 10) * S)
            closed = (hasta - 2 * S).replace(second=0) - MIN
            if closed > (since - 2 * S).replace(second=0) - MIN:
                self.velas(closed)
            since = hasta

    def lote(self, since: datetime, hasta: datetime) -> None:
        b = Batch(hasta=hasta)
        for n in range(round((hasta - since) / S)):
            t = since + (n + 0.7) * S
            b.proofs.append(proof(t))
            for c in self.contratos:
                self._visto(b, c, t)
        for alta, market, symbol, baja, opened in self.conn.execute(SIN_RESPUESTA).fetchall():
            if not opened:
                deep = REGLAS.libro_50
                b.coverage.append((market, symbol, "abierta", alta, t - MIN, None, None, deep))
            if baja:
                b.coverage.append((market, symbol, "cerrada", alta, None, t, None))
        write(self.conn, b)

    def _visto(self, b: Batch, c: Contrato, t: datetime) -> None:
        """A book as deep as the feed of the exchange has it (KS4), its trades and the mark."""
        c.sequence += 10
        best = c.ask(t)
        depth = 50 if REGLAS.libro_50 else 5
        bids, asks = (
            [[str(first + sign * n * D("0.1")), "100000"] for n in range(depth)]
            for first, sign in ((best - D("0.1"), -1), (best, 1))
        )
        levels = (c.sequence, t, Jsonb(bids), Jsonb(asks), None)
        b.books.append((second(t), t, "FUTURES", c.symbol, depth, True, *levels))
        for at, number, price in c.operaciones(t):
            b.trades.append((t, *c.plaza.par, str(nanos(at)), str(number), str(price), "1", "buy"))
        b.marks.append((t, c.symbol, str(millis(t)), str(best)))

    def libros(self, slot: datetime) -> None:
        """The 10 s interval of their books that ended a second ago."""
        for c in self.contratos:
            self.conn.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES (%s, %s, 50, %s, 'valida', %s, 300)",
                (*c.plaza.par, slot, c.sequence),
            )

    def velas(self, minute: datetime) -> None:
        """The candle of the minute, as each exchange gives it, and its marks. KuCoin counts both
        sides of each trade, and has none without trades; Kraken's opens at the close of the one
        before, and is flat and of volume 0 without them (§7.10.2)."""
        for c in self.contratos:
            trades = [price for _, _, price in c.del_minuto(minute)]
            if minute < self.desde:  # the one before it, which it finds closed
                trades = [c.ask(minute)] * 60
            with self.conn.transaction():
                for channel, messages in (("trade", len(trades)), ("mark-price", 60)):
                    self.conn.execute(
                        "INSERT INTO market.data_quality_minute (market, symbol, channel,"
                        " minute_start, flow_state, messages, anomalies, sequence_breaks,"
                        " reconnections) VALUES (%s, %s, %s, %s, 'S1', %s, 0, 0, 0)",
                        (*c.plaza.par, channel, minute, messages),
                    )
                own = trades
                if REGLAS.abre_en_el_cierre:
                    trades = [self.cierres.get(c.symbol, c.ask(minute)), *trades]
                if trades:
                    self.cierres[c.symbol] = trades[-1]
                    seen = (trades[0], max(trades), min(trades), trades[-1])
                    volume, turnover = REGLAS.lados * len(own), REGLAS.lados * sum(own)
                    given = (volume, turnover) if own else (None, None)
                    self.conn.execute(
                        "INSERT INTO market.candles (series, market, symbol, open_time, open, high,"
                        " low, close, volume, turnover, ws_volume, ws_turnover, state, evidence,"
                        " flow_channel, flow_state) VALUES ('last', %s, %s, %s, %s, %s, %s, %s,"
                        " %s, %s, %s, %s, 'cerrada_cruzada', 'vela_cruzada_consistente', 'trade',"
                        " 'S1')",
                        (*c.plaza.par, minute, *seen, volume, turnover, *given),
                    )
                self.conn.execute(
                    "INSERT INTO market.minute_status (market, symbol, minute_start, status,"
                    " candle_state, flow_channel, flow_state, candle_series) VALUES (%s, %s, %s,"
                    " %s, %s, 'trade', 'S1', %s)",
                    (*c.plaza.par, minute, *(CON_VELA if trades else SIN_VELA)),
                )
                marks = [c.ask(minute + (n + 0.7) * S) for n in range(60)]
                self.conn.execute(
                    "INSERT INTO market.candles (series, market, symbol, open_time, open, high,"
                    " low, close, state, evidence, samples, flow_channel, flow_state) VALUES"
                    " ('mark', %s, %s, %s, %s, %s, %s, %s, 'cerrada_propia',"
                    " 'construida_flujo', 60, 'mark-price', 'S1')",
                    (*c.plaza.par, minute, marks[0], max(marks), min(marks), marks[-1]),
                )
            if not REGLAS.abre_en_el_cierre and (minute - T0) // MIN - 1 in c.callados:
                self.acredita(c, minute - MIN)
        for vela in por_contrastar(self.conn, T0, frozenset(), 100, reglas=REGLAS):
            hecha = leer_comprobacion(self.conn, vela, REGLAS)
            if hecha is not None and hecha.resultado is not None:
                escribir_comprobacion(self.conn, hecha)

    def acredita(self, c: Contrato, minute: datetime) -> None:
        """A list of KuCoin with the trades around a minute that has none (§7.6.6)."""
        around = [(nanos(at), n) for at, n, _ in c.hechas if abs(at - minute) < 3 * MIN]
        asked = self.conn.execute("SELECT clock_timestamp()").fetchone()
        assert asked is not None
        start = nanos(minute)
        listed = [{"ts": ts, "sequence": n} for ts, n in around]
        data = {"tradeType": c.plaza.par[0], "list": listed}
        request = {
            "market": c.plaza.par[0],
            "symbol": c.symbol,
            "requested_at": asked[0].isoformat(),
            "received_at": asked[0].isoformat(),
            "interpreter": "mundo",
            "body": json.dumps({"code": "200000", "data": data}),
            "minutes": [
                {
                    "minute": minute.isoformat(),
                    "before": str(max(x for x in around if x[0] < start)[1]),
                    "after": str(min(x for x in around if x[0] >= start + 60 * 10**9)[1]),
                }
            ],
        }
        self.conn.execute("SELECT market.record_quiet(%s)", (Jsonb(request),))


@dataclass(frozen=True)
class Aviso:
    """A signal of a 5m candle that opens in that minute of the history."""

    contrato: int
    minuto: float  # when its candle opens
    direccion: int = 1
    disparo: float = 100.0
    commit: str = "a" * 40
    confirma: float | None = None  # minutes that its transaction takes to be seen


def senal(card: Ficha, symbol: str, aviso: Aviso) -> dict[str, Any]:
    start = T0 + aviso.minuto * MIN
    found = Signal(card.family, "FUTURES", symbol, "5m", start, aviso.direccion,
                   start + 5 * MIN + 20 * S, start, (("atr", 1.0), ("disparo", aviso.disparo)),
                   (None, None), (None, None), ((start, start + 5 * MIN),))  # fmt: skip
    return {
        "signal_id": str(uuid.uuid4()),
        "family": card.family,
        "code_commit": aviso.commit,
        "params_hash": card.params_hash(),
        "market": found.market,
        "symbol": symbol,
        "timeframe": found.timeframe,
        "open_time": start,
        "direction": aviso.direccion,
        "signal_at": found.at,
        "context_open": found.context_open,
        "context_direction": None,
        "context_volatility": None,
        "signal_direction": None,
        "signal_volatility": None,
        "levels": Jsonb(dict(found.levels)),
        "provenance": Jsonb([[a.isoformat(), b.isoformat()] for a, b in found.provenance]),
        "provenance_minutes": 5,
        "rest_only_minutes": 0,
        "run_id": uuid.uuid4(),
        "recorded_at": found.at + S,
    }


class Mundo:
    """An account and its market, whose services are started and killed at the hour of the test.

    The recorder and the owner write over a connection of the administrator, with the clock in
    front of its path as anybody else."""

    def __init__(
        self,
        reloj: RelojBase,
        connect: Callable[[str, type[psycopg.Cursor[Any]]], psycopg.Connection],
        root: Path,
        card: Ficha,
        asks: Iterable[Mapping[float, str]],
        parones: Iterable[tuple[float, float]] = (),
        callados: Mapping[int, Iterable[int]] | None = None,
        raras: Iterable[Rara] = (),
    ) -> None:
        self.reloj, self.connect, self.root, self.card = reloj, connect, root, card
        particiones(reloj.conn)
        self.plan = Planificador(reloj)
        self.cursor = self.plan.cursor()
        self.conn = connect("postgres", self.cursor)
        self.contratos = [
            Contrato(Plaza(self.conn), a, frozenset((callados or {}).get(n, ())))
            for n, a in enumerate(asks)
        ]
        for rara in raras:
            self.contratos[rara.contrato].raras.append(rara)
        for c in self.contratos:
            self._mercado(c)
        self._comisiones()
        self.conn.execute(
            "INSERT INTO config.strategy_versions (family, params_hash, params, ficha,"
            " approved_on, approval) VALUES (%s, %s, '{}', '§12.3.4', '2025-01-01', 'prueba')",
            (card.family, card.params_hash()),
        )
        self.configuracion = self._configuracion()
        self.plan.programa("grabador", Grabador(connect("postgres", self.cursor),
                                                self.contratos, list(parones)))  # fmt: skip
        self.cuenta: int = 0
        self.dicho: list[str] = []  # what the owner's tool said
        self.vivos: dict[str, tuple[Programa, list[psycopg.Connection]]] = {}

    def _mercado(self, c: Contrato) -> None:
        """What was there before: its rules, its fees, the candles of an hour and its funding."""
        now, plaza = self.reloj.ahora, c.plaza
        largest = {"maxBaseOrderSize": "1000000", "maxMarketOrderSize": 1_000_000}
        plaza.metadata(now, now, raw=Jsonb(largest), base_currency=c.symbol[:-5])
        plaza.tiers(now, now, "0.004", "0.005", "0.006")
        plaza.candles(
            now.replace(second=0, microsecond=0) - 2 * MIN, now, count=60, close=c.asks[0]
        )
        following = T0 + 8 * HORA
        for n in range(6, 1, -1):
            plaza.settled(following - n * 8 * HORA, now, "0.0001")
        plaza.announced(now, now, following, "0.0001")

    def _comisiones(self) -> None:
        """The daily observation of the fees, which is of every pair."""
        at, body = self.reloj.ahora, "{}"
        self.conn.execute(
            "INSERT INTO trading.fee_observations (source, received_at, body, body_sha256)"
            " VALUES (%s, %s, %s, %s)",
            (FUENTE, at, body, hashlib.sha256(body.encode()).hexdigest()),
        )
        for c in self.contratos:
            self.conn.execute(
                "INSERT INTO trading.fee_observation_pairs (source, received_at, market, symbol,"
                " identity) VALUES (%s, %s, %s, %s, '0.0006')",
                (FUENTE, at, *c.plaza.par),
            )

    def _configuracion(self) -> Configuracion:
        """That of the repository, with a set of these contracts and the card of the test."""
        said = leer(REPO / "config" / "procesos.json", REPO)
        folder = self.root / "conjunto"
        folder.mkdir()
        files = Carpeta(folder)
        both = SideValues(long=D("0.001"), short=D("0.001"))
        ejecucion = said.modelo.tiempos(said.latencia).tau_ejec
        files.params = params(
            version="mundo",
            b_d={c.symbol: both for c in self.contratos},
            g_1m={c.symbol: D("0.002") for c in self.contratos},
            t_max_seconds={self.card.family: {VERSION: 86_400}},
            tau_exec_seconds=int(ejecucion / S),
        )
        files.files = capture(contracts=[CONTRACT | {"symbol": c.symbol} for c in self.contratos])
        for name, body in files.files.items():
            (files.capture / name).write_bytes(body)
        files.set.write_bytes(canonicalize(files.params.model_dump()))
        files.write_record()
        return replace(
            said,
            aprobados=files.approved,
            propuesta=files.propose(),
            propuesta_invalida=None,
            fichas={(self.card.family, self.card.params_hash()): self.card},
            version_riesgo=lambda commit, digest: None if commit == OTRO_COMMIT else VERSION,
        )

    # -- who does something --------------------------------------------------------------------

    def ordena(self, *orden: str) -> None:
        """The owner, with their tool, as if they had typed it."""
        name = NOMBRE if NOMBRE in orden else orden[-1][:8]  # what has to be typed to confirm it
        said = Consola(self.dicho.append)

        def conecta() -> psycopg.Connection:
            conn = self.connect("postgres", self.cursor)
            conn.execute(f"SET ROLE {OWNER}")
            return conn

        if done := propietario.main([*orden, "--confirmo", name], conecta, said):
            raise AssertionError(f"{orden}: {done}, {self.dicho[-3:]}")

    def abre(self, capital: str = "10000") -> int:
        """The owner opens the account."""
        self.ordena("abrir", NOMBRE, "--capital", capital)
        [(self.cuenta,)] = self.filas("SELECT paper_account_id FROM trading.paper_accounts")
        return self.cuenta

    def corre(self, minutos: float) -> None:
        """Everybody, until that minute of the history."""
        self.plan.corre(T0 + minutos * MIN)

    def avisa(self, avisos: Iterable[Aviso]) -> None:
        """svc-strategy: each signal when it is given."""
        rows = []
        for aviso in avisos:
            row = senal(self.card, self.contratos[aviso.contrato].symbol, aviso)
            seen = row["recorded_at"] + (aviso.confirma or 0) * MIN
            rows.append((seen, row))
        conn = self.connect("postgres", self.cursor)

        def cuerpo(programa: Programa) -> None:
            for seen, row in sorted(rows, key=lambda r: r[0]):
                programa.hasta(seen)
                conn.execute(SENAL, row)

        self.plan.programa("svc-strategy", cuerpo)

    def pide(self, minuto: float, orden: Callable[[], Sequence[str]]) -> None:
        """The owner, in that minute: what they type then."""
        self.hace("propietario", minuto, lambda: self.ordena(*orden()))

    def hace(self, quien: str, minuto: float, que: Callable[[], object]) -> None:
        """Whatever else, in that minute."""

        def cuerpo(programa: Programa) -> None:
            programa.hasta(T0 + minuto * MIN)
            que()

        self.plan.programa(quien, cuerpo)

    def arranca(self, servicio: str) -> Programa:
        """A process of a service, from this instant on."""
        role = {"riesgo": "kbot_risk", "broker": "kbot_broker", "watchdog": "kbot_watchdog"}
        opened: list[psycopg.Connection] = []

        def conectar() -> psycopg.Connection:
            opened.append(self.connect(role[servicio], self.cursor))
            return opened[-1]

        def sesiones() -> AbstractContextManager[Sesion]:
            return abrir(conectar, self.cuenta)

        def cuerpo(programa: Programa) -> None:
            def avisar(_: str) -> None:
                pass

            serve: tuple[Any, Callable[[Sesion], None]]
            if servicio == "riesgo":
                serve = sesiones, servir_riesgo(self.configuracion, programa, avisar)
            elif servicio == "broker":
                serve = sesiones, servir_broker(self.configuracion, programa, avisar)
            else:
                folder = self.root / "registro"
                folder.mkdir(exist_ok=True)
                notebook = Cuaderno(Registro(folder, programa.ahora), self.cuenta)
                loop = watchdog.Bucle(notebook, programa, avisar)
                serve = con_registro(sesiones, loop), servir_watchdog(self.configuracion, loop)
            mantener(*serve, programa, avisar)

        found = self.plan.programa(f"svc-{servicio}", cuerpo)
        self.vivos[servicio] = found, opened
        return found

    def mata(self, servicio: str) -> None:
        """Its process ends between two turns, and its connections with it."""
        programa, opened = self.vivos.pop(servicio)
        self.plan.mata(programa)
        for conn in opened:
            conn.close()

    def acaba(self) -> None:
        self.plan.acaba()

    def filas(self, query: str, *args: Any) -> list[tuple[Any, ...]]:
        return self.conn.execute(query, args).fetchall()


class Carta(Gestora):  # type: ignore[misc]
    """A card whose positions last seven minutes at most."""

    def time_limit(self, entry_minute: datetime) -> datetime:
        return entry_minute + 7 * MIN


class Historia:
    """Fifteen minutes, and a day later, in which all that a turn may be happens once at least.

    | Contract | What becomes of its entry |
    |---|---|
    | 0 | the target |
    | 1 | the stop, by a trade that arrives when that hour was already supervised |
    | 2 | its stop is moved, and it goes out by its time |
    | 3, 9 | both services die in the same second, with one of them authorized and the other not
      yet decided: a reservation that expires, and an intent that is refused later |
    | 4 | it falls through its stop: the limit of the day |
    | 5 | a trade comes with two prices: no bound, which its owner gives up; and a declaration |
    | 6 | the target, over a minute without trades; and, once released, an objection |
    | 7, 8 | the owner pauses before they are consumed, and that is what their consumption finds |
    | 10, 11 | still not consumed when that limit comes, for the base refuses it to
      ``svc-broker``: a turn of ``svc-risk`` cancels both |
    | 12 | it falls with ``svc-risk`` dead: the drawdown, and ``svc-watchdog`` acts |
    | 13 | its signal is seen a second before the evaluation, which does not have its candles yet:
      the next one reads it |
    | 14 | its signal is of a version that ``svc-risk`` does not know until it starts again |
    """

    INICIO: Final = T0 - 2 * MIN
    FIN: Final = 15.0
    ASKS: Final = (
        {0: "99", 1.2: "101", 4: "103.5"},
        {0: "99", 1.2: "101"},
        {0: "99", 3.2: "101", 4.9: "102"},
        {0: "99", 4.2: "101"},
        {0: "99", 7.2: "101", 11.55: "40"},
        {0: "99", 7.2: "101", 12.5: "103.5"},
        {0: "99", 1.2: "101", 4.2: "103.5"},
        {0: "99", 8.2: "101"},
        {0: "99", 8.2: "101"},
        {0: "99", 4.2: "101"},
        {0: "99", 10.2: "101"},
        {0: "99", 10.2: "101"},
        {0: "99", 7.2: "101", 13.2: "40"},
        {0: "99"},
        {0: "99"},
    )
    # when the candle of each signal opens: it waits for its price as long as one of them lasts
    VELAS: Final = (-5, -5, -5, -5, 0, 0, -5, 0, 0, -5, 5, 5, 0)
    TARDIAS: Final = (Aviso(13, -5, confirma=23 / 60), Aviso(14, -5, commit=OTRO_COMMIT))
    CALLADO: Final = 3
    PARON: Final = (3.0, 3.2)  # of the recorder: the batch of before it is the last for a while
    RARAS: Final = (Rara(1, 4.6, "99.5", atraso=10), Rara(5, 12.2, "98", repetida=True))

    def __init__(self, reloj: RelojBase, connect: Any, root: Path) -> None:
        self.mundo = Mundo(
            *(reloj, connect, root, self.ficha(), self.ASKS, [self.PARON]),
            callados={6: [self.CALLADO]},
            raras=self.RARAS,
        )

    @staticmethod
    def ficha() -> Carta:
        return Carta(fixed=103.0, trail={T0 + 5 * MIN: 100.5})

    @classmethod
    @contextmanager
    def sin_trabajo(cls) -> Iterator[None]:
        """At the last batch before the recorder stops, no step has work enough. One that dies
        waits for its time, but that wait is of the process: the next ``svc-broker`` tries it again
        with the same batch. So must it be when the history is given again."""
        real, last = broker.avanzar, T0 + cls.PARON[0] * MIN - S

        def avanzar(
            vivo: Any, caso: Any, mercado: Any, hasta: datetime, *rest: Any, **kw: Any
        ) -> Any:
            if hasta == last:
                raise SinTrabajo("como si no cupiera")
            return real(vivo, caso, mercado, hasta, *rest, **kw)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(broker, "avanzar", avanzar)
            yield

    def corre(self, hasta: float = FIN) -> Mundo:
        with self.sin_trabajo():
            return self._corre(hasta)

    def _corre(self, hasta: float) -> Mundo:
        m = self.mundo
        m.corre(-1)
        m.abre()
        for service in ("riesgo", "broker", "watchdog"):
            m.arranca(service)
        m.avisa([*(Aviso(n, opens) for n, opens in enumerate(self.VELAS)), *self.TARDIAS])
        self._propietario()
        self._despues()

        def muere_al_decidir() -> None:
            """The second one that it was going to authorize."""
            risk, seen = m.vivos["riesgo"][0], []

            def ante(text: str) -> None:
                if "trading.authorize(" in text:
                    seen.append(text)
                    if len(seen) == 2:
                        risk.muere_ya()

            risk.ante = ante

        def no_consume() -> None:
            broker = m.vivos["broker"][0]

            def ante(text: str) -> None:
                if "trading.consume(" in text and m.reloj.ahora < T0 + 11.8 * MIN:
                    raise psycopg.errors.LockNotAvailable("como si alguien tuviera la cuenta")

            broker.ante = ante

        def ya_la_conoce() -> None:
            m.configuracion = replace(m.configuracion, version_riesgo=lambda *_: VERSION)
            m.arranca("riesgo")

        now = 0.1 / 60  # what comes in the same second
        for minute, act in (
            (3.05, lambda: m.mata("broker")),
            (3.1, lambda: m.arranca("broker")),
            (5.4, muere_al_decidir),
            (5.5 + now, lambda: m.mata("broker")),
            (5.6, lambda: m.mata("riesgo")),
            (6.2, lambda: m.arranca("riesgo")),
            (7.8, lambda: m.arranca("broker")),
            (9.5 + now, lambda: m.mata("broker")),
            (9.9, lambda: m.arranca("broker")),
            (11.4, no_consume),
            (13.0, lambda: m.mata("riesgo")),
            (14.3, ya_la_conoce),
        ):
            m.corre(min(minute, hasta))
            if minute < hasta:
                act()
        m.corre(hasta)
        return m

    def _propietario(self) -> None:
        m, hold = self.mundo, str(uuid.uuid4())
        m.pide(-0.4, lambda: ("quitar-pausa", NOMBRE, "--causa", "empieza el simulado"))
        m.pide(2.0, lambda: ("conservar", "--desde", T0.isoformat(), "--retencion", hold))
        m.pide(3.0, lambda: ("dejar-de-conservar", hold))
        m.pide(6.0, lambda: ("accion", NOMBRE, "reiniciar_pico"))
        m.pide(9.6, lambda: ("pausar", NOMBRE, "--causa", "un momento"))
        m.pide(9.8, lambda: ("quitar-pausa", NOMBRE, "--causa", "ya está"))
        m.pide(13.4, lambda: ("renunciar", NOMBRE, self._resultado(5), "--motivo", "lo acepto"))

    def _despues(self) -> None:
        """A trade of the silent minute that is known late, and the archiver, which looks at it."""
        m = self.mundo
        late = (m.contratos[6].symbol, T0 + self.CALLADO * MIN)
        m.hace("grabador tardío", 8.6, lambda: m.conn.execute(
            "INSERT INTO market.trading_seen_late (market, symbol, minute_start, received_at)"
            " VALUES ('FUTURES', %s, %s, now())", late))  # fmt: skip
        archiver = m.connect("kbot_archive", m.cursor)
        m.hace("archivador", 9.0, lambda: archiver.execute(
            "SELECT market.object_results(%s)", (T0.date(),)))  # fmt: skip

    def _resultado(self, contrato: int) -> str:
        [(result,)] = self.mundo.filas(
            "SELECT r.result_id::text FROM trading.sim_results r"
            " JOIN trading.paper_positions p USING (position_id) WHERE p.symbol = %s",
            self.mundo.contratos[contrato].symbol,
        )
        return str(result)

    def un_dia_despues(self) -> None:
        """Everything stops, and 25 h later the owner declares what never came of a life that is
        still alive: a minute of after the last batch."""
        m = self.mundo
        m.acaba()
        m.reloj.pon(T0 + 25 * HORA + self.FIN * MIN)
        [(position,)] = m.filas(
            "SELECT position_id FROM trading.paper_positions WHERE symbol = %s",
            m.contratos[5].symbol,
        )
        moment = (T0 + (self.FIN + 2) * MIN).isoformat()
        given = ("declarar", NOMBRE, position, "minuto_vacio", moment, "--motivo", "no llegó")
        m.ordena(*given)


__all__ = ["MIN", "T0", "Aviso", "Historia", "Mundo", "Rara", "S"]
