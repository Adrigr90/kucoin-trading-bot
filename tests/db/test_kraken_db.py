"""The recorder of Kraken in its own database (02 §7.10, F5-K1b), in the PostgreSQL of the CI.

The database ``kbot_kraken`` is made as in the server, with the same migrations and roles, and the
recorder writes in it what a simulated Kraken tells it (``tests.unit.kraken.plaza``). What is
compared is always what that Kraken says, never what the recorder computed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.db import conexion
from kbot.ingest import __main__ as entrada_kucoin
from kbot.ingest.alimentador import Alimentador
from kbot.ingest.alimento import Alimento
from kbot.ingest.service import Recorder
from kbot.kraken import __main__ as entrada_kraken
from kbot.kraken import grabador
from kbot.kraken.almacen import HORA, AlmacenDB, Distinta
from kbot.kraken.grabador import _liquidada
from kbot.kraken.traductor import Contrato, Traductor, nombre
from kbot.market import store
from kbot.market.reference import FundingRow
from kbot.market.reglas import KRAKEN
from tests.db.conftest import create_partitions
from tests.unit.kraken.grabacion import CorrienteMuda, Grabacion
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, T0, operacion
from tests.unit.kraken.plaza import EPOCA, MINUTO, Plaza, S, libro
from tests.unit.sim.reglas import rechaza

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
BASE = "kbot_kraken"
RAIZ = Path(__file__).parents[2]
BTC, ETH = "PF_XBTUSD", "PF_ETHUSD"
MEDIANOCHE = datetime(2026, 12, 28, tzinfo=UTC)
DIAS = (date(2026, 12, 24), date(2026, 12, 29))
S1 = timedelta(seconds=1)


@pytest.fixture(scope="module")
def base(connect: Connect, pghost: str) -> Iterator[str]:
    """``kbot_kraken`` with every migration, and the days of these tests."""
    with connect("postgres") as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {BASE} WITH (FORCE)")
        admin.execute(f"CREATE DATABASE {BASE} OWNER kbot_owner")
        done = subprocess.run(
            [sys.executable, "tests/db/migra.py", "upgrade", "head"],
            cwd=RAIZ,
            env=os.environ
            | {"KBOT_DB_ADMIN_URL": f"postgresql+psycopg://postgres@/{BASE}?host={pghost}"},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        # nothing here measures a power cut, and there are many small writes
        admin.execute(f"ALTER DATABASE {BASE} SET synchronous_commit = off")
        with connect("postgres", dbname=BASE) as conn:
            create_partitions(conn, *DIAS)
        yield BASE
        admin.execute(f"DROP DATABASE IF EXISTS {BASE} WITH (FORCE)")


@pytest.fixture
def jefe(base: str, connect: Connect) -> Iterator[psycopg.Connection]:
    """The administrator of a database of Kraken with nothing recorded."""
    with connect("postgres", dbname=base) as conn:
        _vacia(conn)
        yield conn


@pytest.fixture
def ingest(jefe: psycopg.Connection, connect: Connect) -> Iterator[psycopg.Connection]:
    with connect("kbot_ingest", dbname=jefe.info.dbname) as conn:
        yield conn


@pytest.fixture(autouse=True)
def _sin_red(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(grabador, "Corriente", CorrienteMuda)


def _vacia(conn: psycopg.Connection) -> None:
    tables = conn.execute(
        "SELECT string_agg(format('market.%I', c.relname), ', ') FROM pg_class AS c"
        " WHERE c.relnamespace = 'market'::regnamespace AND c.relkind IN ('r', 'p')"
        " AND NOT c.relispartition AND c.relname <> 'exchange'"
    ).fetchone()
    assert tables is not None
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")  # they are insert-only
        for table in tables[0].split(", "):  # few rows: faster than to empty each partition
            conn.execute(f"DELETE FROM {table}")


def corre(coroutine: Coroutine[Any, Any, None]) -> None:
    asyncio.run(coroutine)


# --- what the base has, against what Kraken said -----------------------------------------------


def _contrasta(conn: psycopg.Connection, plaza: Plaza, names: list[str]) -> dict[str, Any]:
    """Every row is what Kraken said, whatever happened to the recorder. The minutes of each
    series, by contract."""
    found: dict[str, Any] = {}
    for name in names:
        symbol = name.replace("_", "")
        shift = Decimal("0.0305")
        rows = conn.execute(
            "SELECT series, open_time, open, high, low, close, volume, turnover, state, evidence,"
            " flow_state, ws_volume FROM market.candles WHERE symbol = %s",
            (symbol,),
        ).fetchall()
        for series, at, *ohlc, volume, turnover, state, evidence, flow, own in rows:
            truth = plaza.vela(name, at)
            prices = [truth.open, truth.high, truth.low, truth.close]
            if series == "last":
                assert [*ohlc, volume, turnover] == [*prices, truth.volume, truth.turnover], at
                assert state in ("cerrada_cruzada", "cerrada_rest"), (symbol, at, state)
                assert (state == "cerrada_cruzada") == (flow == "S1")
                assert own is None or own == truth.volume
            elif series == "index":
                assert evidence == "vela_exchange" and ohlc == [p + shift for p in prices], at
            else:
                second = (at - T0) // S1
                marks = [Decimal(plaza.mark(name, second + k)[1]) / 100 for k in range(60)]
                assert evidence == "segundos_exchange"
                assert ohlc == [marks[0], max(marks), min(marks), marks[-1]], at
            found.setdefault(symbol, {}).setdefault(series, set()).add(at)
        rates = conn.execute(
            "SELECT kind, funding_time, rate, origen, recorded_at FROM market.funding_rates"
            " WHERE symbol = %s",
            (symbol,),
        ).fetchall()
        for kind, at, rate, origin, _ in rates:
            assert rate == plaza.tasa(name, at), (symbol, at)
            assert (origin is None) == (kind == "previsto")
        found.setdefault(symbol, {})["tasas"] = {r[1] for r in rates if r[0] == "liquidado"}
    return found


def _minutos(desde: datetime, hasta: datetime) -> set[datetime]:
    """The minutes from ``desde`` up to ``hasta``, without it."""
    return {desde + k * MINUTO for k in range((hasta - desde) // MINUTO)}


# --- a day ------------------------------------------------------------------------------------


def test_a_whole_day_is_the_one_of_kraken(
    ingest: psycopg.Connection, jefe: psycopg.Connection, feed_off: None
) -> None:
    """From 23:57 to 00:08 of two days later, without a cut: every minute with its three candles,
    in S1 and agreeing, each hour with its rate, and the day closed."""
    start = MEDIANOCHE - timedelta(days=1, minutes=3)
    plaza = Plaza([BTC, ETH], ahora=start)

    async def scenario() -> None:
        run = Grabacion(plaza, AlmacenDB(ingest), cada=20)
        await run.arranca()
        await run.avanza(MEDIANOCHE + 8 * MINUTO, paso=20)
        await run.para()
        assert run.corriente.anomalias == 0

    corre(scenario())
    found = _contrasta(jefe, plaza, [BTC, ETH])
    day = _minutos(MEDIANOCHE - timedelta(days=1), MEDIANOCHE)
    for symbol in ("PFXBTUSD", "PFETHUSD"):
        for series in ("last", "mark", "index"):
            assert day <= found[symbol][series], (symbol, series)
        assert found[symbol]["tasas"] == {MEDIANOCHE + k * HORA for k in range(-25, 1)}
    states = jefe.execute(
        "SELECT channel, flow_state, count(*) FROM market.data_quality_minute"
        " WHERE minute_start >= %s AND minute_start < %s GROUP BY 1, 2 ORDER BY 1, 2",
        (MEDIANOCHE - timedelta(days=1), MEDIANOCHE),
    ).fetchall()
    counted = {(channel, state): n for channel, state, n in states}
    assert counted["trade", "S1"] == counted["kline", "S1"] == counted["mark-price", "S2"] == 2880
    assert not {k for k in counted if k[0] in ("trade", "kline", "mark-price") and k[1] == "S3"}
    closed = jefe.execute(
        "SELECT count(*) FROM market.minute_status WHERE minute_start >= %s AND minute_start < %s",
        (MEDIANOCHE - timedelta(days=1), MEDIANOCHE),
    ).fetchone()
    assert closed is not None and closed[0] >= 2880
    origins = jefe.execute(
        "SELECT origen, count(*) FROM market.funding_rates WHERE kind = 'liquidado' GROUP BY 1"
    ).fetchall()
    assert dict(origins) == {"vigente": 52}
    assert jefe.execute("SELECT count(*) FROM market.exhausted_index_rebuilds").fetchone() == (0,)
    assert jefe.execute("SELECT count(*) FROM trading.paper_accounts").fetchone() == (0,)


# --- a stop at any point ----------------------------------------------------------------------


class Caida(RuntimeError):
    """The process dies here."""


ESCRITURAS = (
    "write_universe",
    "write_instruments",
    "write_risk_tiers",
    "write_tick",
    "write_last_candles",
    "write_index_candles",
    "write_funding",
    "escribe_tasas",
    "close_day",
)


class AlmacenRapido(AlmacenDB):
    """A day takes two seconds to close: only the stops at that point wait for it."""

    def __init__(self, conn: psycopg.Connection, cierra: bool) -> None:
        super().__init__(conn)
        self.cierra = cierra

    def close_day(self, market: str, symbol: str, day: datetime) -> int:
        return super().close_day(market, symbol, day) if self.cierra else 0


class AlmacenFragil(AlmacenRapido):
    """It dies in the call ``donde`` = (method, which one, whether it was already written)."""

    def __init__(self, conn: psycopg.Connection, donde: tuple[str, int, bool] | None) -> None:
        super().__init__(conn, donde is not None and donde[0] == "close_day")
        self.veces: Counter[str] = Counter()
        self.donde = donde
        for name in ESCRITURAS:
            setattr(self, name, self._rompe(name, getattr(self, name)))

    def _rompe(self, name: str, method: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any) -> Any:
            self.veces[name] += 1
            here = self.donde is not None and self.donde[:2] == (name, self.veces[name])
            if here and self.donde is not None and not self.donde[2]:
                raise Caida(name)
            result = method(*args)
            if here:
                raise Caida(name)
            return result

        return call


# Not on the minute: a connection is never up in the instant in which the recorder starts.
INICIO, FIN = MEDIANOCHE - 5 * MINUTO + 40 * S1, MEDIANOCHE + 9 * MINUTO


async def _con_caida(
    conn: psycopg.Connection, donde: tuple[str, int, bool] | None
) -> tuple[Plaza, AlmacenFragil, datetime | None]:
    """A recording across a midnight, and across an hour, that dies at ``donde`` and is started
    again 25 s later."""
    plaza = Plaza([BTC, ETH], ahora=INICIO)
    sink = AlmacenFragil(conn, donde)
    run = Grabacion(plaza, sink, cada=10)
    died = None
    try:
        await run.arranca()
        await run.avanza(FIN)
    except Caida:
        died = plaza.ahora
        plaza.ahora += timedelta(seconds=25)
        again = Grabacion(plaza, AlmacenRapido(conn, sink.cierra), cada=10)
        await again.arranca()
        await again.avanza(FIN)
    return plaza, sink, died


def _puntos() -> list[tuple[str, int, bool]]:
    """The first call of each kind, the second and one of the middle, before and after writing."""
    calls = {"close_day": (1, 2), "write_universe": (1, 2), "write_funding": (1, 2)}
    calls |= {"write_instruments": (1, 2), "write_risk_tiers": (1, 3)}
    calls |= {"escribe_tasas": (1, 2, 4)}
    return [
        (name, n, written)
        for name in ESCRITURAS
        for n in calls.get(name, (1, 2, 5))
        for written in (False, True)
    ]


def test_every_kind_of_write_happens_in_the_recording_of_the_stops(
    ingest: psycopg.Connection, feed_off: None
) -> None:
    async def scenario() -> None:
        _, sink, died = await _con_caida(ingest, None)
        assert died is None
        for name, n, _ in _puntos():
            assert sink.veces[name] >= n, (name, sink.veces[name])

    corre(scenario())


@pytest.mark.parametrize("donde", _puntos(), ids=lambda p: f"{p[0]}-{p[1]}-{p[2]}")
def test_a_stop_at_any_write_loses_only_the_minutes_it_was_stopped(
    ingest: psycopg.Connection,
    jefe: psycopg.Connection,
    feed_off: None,
    donde: tuple[str, int, bool],
) -> None:
    async def scenario() -> None:
        plaza, _, died = await _con_caida(ingest, donde)
        assert died is not None
        found = _contrasta(jefe, plaza, [BTC, ETH])
        # those that had not ended, or not been written yet, and the one of the new start
        touched = _minutos((died - 2 * MINUTO).replace(second=0), died + 2 * MINUTO)
        wanted = _minutos(INICIO + 20 * S1, FIN - 5 * MINUTO) - touched
        for symbol in ("PFXBTUSD", "PFETHUSD"):
            for series in ("last", "mark", "index"):
                assert wanted <= found[symbol][series], (symbol, series, died)
            assert found[symbol]["tasas"] == {MEDIANOCHE - HORA, MEDIANOCHE}
        assert jefe.execute("SELECT count(*) FROM market.exhausted_index_rebuilds").fetchone() == (
            0,
        )

    corre(scenario())


# --- the rates --------------------------------------------------------------------------------


def _liquidadas(conn: psycopg.Connection, symbol: str = "PFXBTUSD") -> dict[datetime, Any]:
    rows = conn.execute(
        "SELECT funding_time, rate, origen, recorded_at FROM market.funding_rates"
        " WHERE symbol = %s AND kind = 'liquidado' ORDER BY funding_time",
        (symbol,),
    ).fetchall()
    return {row[0]: row[1:] for row in rows}


def test_the_rates_of_a_long_stop_with_refusals_and_a_death_between_two_rows(
    ingest: psycopg.Connection,
    jefe: psycopg.Connection,
    feed_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KR9: six hours stopped. Kraken refuses the history at first; then the recorder dies after
    three of the rows of the first contract; and the next run writes only what is left."""
    start = T0 + 3 * MINUTO
    plaza = Plaza([BTC, ETH], ahora=start)
    before = datetime.now(UTC)

    async def scenario() -> None:
        run = Grabacion(plaza, AlmacenDB(ingest))
        await run.arranca()
        await run.avanza(start + MINUTO)
        await run.para()
        assert set(_liquidadas(jefe)) == {T0}
        plaza.ahora = T0 + 6 * HORA + 10 * MINUTO
        plaza.falla = lambda ruta, _symbol: ruta == "funding"
        second = Grabacion(plaza, AlmacenDB(ingest))
        await second.arranca()
        await second.avanza(plaza.ahora + 2 * MINUTO)
        assert set(_liquidadas(jefe)) == {T0, T0 + 6 * HORA}
        plaza.falla = lambda _ruta, _symbol: False
        rows = [0]
        write = store.write_funding

        def dies(conn: psycopg.Connection, given: list[FundingRow]) -> None:
            if any(r.origen == "historia" for r in given):
                rows[0] += 1
                if rows[0] == 4:
                    raise Caida("between two rows")
            write(conn, given)

        monkeypatch.setattr(store, "write_funding", dies)
        with pytest.raises(Caida):
            await second.avanza(plaza.ahora + 12 * MINUTO, paso=15)
        monkeypatch.setattr(store, "write_funding", write)
        kept = _liquidadas(jefe, "PFETHUSD") | _liquidadas(jefe)
        assert sum(1 for h in kept if kept[h][1] == "historia") == 3
        third = Grabacion(plaza, AlmacenDB(ingest))
        await third.arranca()
        await third.avanza(plaza.ahora + MINUTO)

    corre(scenario())
    _contrasta(jefe, plaza, [BTC, ETH])
    for symbol in ("PFXBTUSD", "PFETHUSD"):
        kept = _liquidadas(jefe, symbol)
        assert {h: origin for h, (_, origin, _) in kept.items()} == {
            T0: "vigente",
            **{T0 + k * HORA: "historia" for k in range(1, 6)},
            T0 + 6 * HORA: "vigente",
        }
        # when each one is known is the clock of the base, never its hour (KR13)
        assert all(before <= at <= datetime.now(UTC) for _, _, at in kept.values())


def test_the_hours_of_a_contract_are_those_in_which_it_was_in_the_universe(
    ingest: psycopg.Connection, jefe: psycopg.Connection
) -> None:
    sink = AlmacenDB(ingest)
    plaza = Plaza([BTC, ETH])

    def evalua(at: datetime, *members: str) -> None:
        plaza.volumen = {n: (100 if n in members else 0) for n in plaza.nombres}
        contracts = {n.replace("_", ""): plaza.contrato(n) for n in plaza.nombres}
        tickers = plaza._datos("tickers", None, {})["tickers"]
        sink.write_universe(grabador.universo(contracts, tickers, evaluated_at=at))

    evalua(T0 + 20 * MINUTO, BTC, ETH)
    evalua(T0 + 3 * HORA, BTC)
    evalua(T0 + 5 * HORA + 30 * MINUTO, BTC, ETH)
    evalua(T0 + 14 * HORA, BTC)  # that of tomorrow, written before it is in force
    missing = sink.horas_sin_tasa(T0 + 7 * HORA)
    assert missing == {
        "PFXBTUSD": [T0 + k * HORA for k in range(7)],
        "PFETHUSD": [T0 + k * HORA for k in (0, 1, 2, 5, 6)],
    }
    rows = [_liquidada("PFXBTUSD", T0 + k * HORA, "0.001", "historia") for k in range(7)]
    assert sink.escribe_tasas(rows) == []
    assert sink.horas_sin_tasa(T0 + 7 * HORA) == {"PFETHUSD": missing["PFETHUSD"]}


def test_a_rate_is_written_once_and_never_changed(
    ingest: psycopg.Connection, jefe: psycopg.Connection
) -> None:
    sink = AlmacenDB(ingest)
    assert sink.escribe_tasas([_liquidada("PFXBTUSD", T0, "0.001", "vigente")]) == []
    first = _liquidadas(jefe)
    assert sink.escribe_tasas([_liquidada("PFXBTUSD", T0, "0.0010", "historia")]) == []
    other = sink.escribe_tasas([_liquidada("PFXBTUSD", T0, "0.002", "historia")])
    assert other == [Distinta("PFXBTUSD", T0, Decimal("0.001"), Decimal("0.002"))]
    assert _liquidadas(jefe) == first
    with rechaza("KR9", psycopg.errors.CheckViolation, "funding_rates_origen_check"):
        sink.escribe_tasas([_liquidada("PFXBTUSD", T0 + HORA, "0.001", "ticker")])


# --- a candle and its contrast ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("lost_live", "lost_feed", "state", "motivos"),
    [
        ((), (), "cerrada_cruzada", ()),
        ((2,), (), "discrepante", ()),
        ((), (0,), "cerrada_cruzada", ("maximo", "volumen")),
        ((), (0, 1, 2), "cerrada_cruzada", ("rest_sin_feed", "maximo", "minimo", "cierre")),
    ],
)
def test_the_way_of_a_candle_up_to_its_contrast(
    ingest: psycopg.Connection,
    jefe: psycopg.Connection,
    connect: Connect,
    feed_off: None,
    lost_live: tuple[int, ...],
    lost_feed: tuple[int, ...],
    state: str,
    motivos: tuple[str, ...],
) -> None:
    """KR5 and KR6: the minute 5, with its three trades; ``lost_live`` never reached the
    recorder's candle, and ``lost_feed`` is not in its feed. And the quiet minute after it."""
    from tests.db.test_alimento import covered

    with connect("kbot_archive", dbname=BASE) as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")
    # Two days before the others: the batches of the feed are of now, after their minutes.
    start = T0 - timedelta(days=2)
    plaza = Plaza([BTC], ahora=start)
    minute = start + 5 * MINUTO
    trades = plaza.operaciones(BTC, minute)

    async def scenario() -> None:
        run = Grabacion(plaza, AlmacenDB(ingest))
        run.perdidas = {trades[k].trade_id for k in lost_live}
        await run.arranca()
        await run.avanza(start + 9 * MINUTO)

    corre(scenario())
    row = jefe.execute(
        "SELECT state, volume, turnover FROM market.candles WHERE series = 'last'"
        " AND symbol = 'PFXBTUSD' AND open_time = %s",
        (minute,),
    ).fetchone()
    truth = plaza.vela(BTC, minute)
    assert row == (state, truth.volume, truth.turnover)

    zero = (T0 - EPOCA) // S1 * S
    rows = [
        (None, "FUTURES", "PFXBTUSD", str(zero + op.ns), str(op.trade_id),
         str(Decimal(op.ticks) / 100), str(Decimal(op.pasos) / 10), op.lado)
        for k, op in enumerate(trades) if k not in lost_feed
    ]  # fmt: skip
    covered(jefe, ingest, "PFXBTUSD", minute - 10 * S1, rows)
    sink = AlmacenDB(ingest)
    seen = {}
    for vela in sink.feed_check_candidates(minute, frozenset(), 10):
        assert vela.anterior == plaza.vela(BTC, vela.minute - MINUTO).close
        seen[vela.minute] = sink.check_feed_minute(vela)
    assert {minute, minute + MINUTO} <= set(seen)
    kept = jefe.execute(
        "SELECT minute, motivos, trades FROM market.feed_rest_checks ORDER BY minute LIMIT 2"
    ).fetchall()
    assert kept[0] == (minute, ",".join(motivos) if motivos else "", 3 - len(lost_feed))
    assert kept[1] == (minute + MINUTO, "", 0)


def test_an_instant_goes_and_comes_back_whole(
    ingest: psycopg.Connection, jefe: psycopg.Connection, connect: Connect
) -> None:
    """KR12: the same instant, with a fraction below the ms, by a trade, a book and a mark, from
    Kraken's text to the base. KS4: of a contract recorded with 50 levels, the feed has 5."""
    with connect("kbot_archive", dbname=BASE) as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")
    import uuid

    from tests.db.test_alimento import interest

    sink = AlmacenDB(ingest)
    start = sink.feed_start()

    def ahora() -> datetime:
        return datetime.now(UTC)

    async def espera() -> datetime:
        second = ahora().replace(microsecond=0) + S1
        while ahora() <= second:
            await asyncio.sleep(0.02)
        return second

    async def scenario() -> int:
        begins = await espera()
        feeder = Alimentador(
            Alimento(
                begins,
                ultimo_lote=start.ultimo_lote,
                marca=start.marca,
                abiertas=start.abiertas,
                desconexiones=start.desconexiones,
                markets=KRAKEN.mercados,
            ),
            KRAKEN,
        )
        feeder.universo([("FUTURES", "PFXBTUSD")], l50=[("FUTURES", "PFXBTUSD")])
        translator = Traductor([Contrato("PFXBTUSD", PRECIO, CANTIDAD, True)])
        feeder.estado("FUTURES", "connected", ahora(), "", ahora())
        interest(jefe, f"kraken-{uuid.uuid4()}", True, symbol="PFXBTUSD")
        at = ahora()
        ns = (at - T0) // timedelta(microseconds=1) * 1000 + 789
        plaza = Plaza([BTC])
        ticker = plaza.ticker(BTC, ns // S)
        ticker["data"][0]["timestamp"] = operacion(1, ns, 1, 1)["data"][0]["timestamp"]
        book = libro(BTC, 10).snapshot(ns)
        for message in (operacion(7, ns, 10_000, 15), book, ticker):
            read = ahora()
            for inner in translator.mensaje(message, read).mensajes:
                feeder.mensaje("FUTURES", inner, read)
        for _ in range(2):
            feeder.frontera(await espera())
            feeder.feed.interes(*sink.feed_interest())
            lote = feeder.feed.lote()
            assert lote is not None
            assert sink.write_feed(lote)
            feeder.feed.escrito(lote)
        assert feeder.anomalias == 0
        return (T0 - EPOCA) // S1 * S + ns

    async def todo() -> None:
        whole.append(await scenario())

    whole: list[int] = []
    corre(todo())
    exact = whole[0]
    micros = EPOCA + timedelta(microseconds=exact // 1000)
    trade = jefe.execute("SELECT kucoin_time, sequence, size FROM market.feed_trades").fetchone()
    assert trade == (str(exact), "7", "1.5")
    mark = jefe.execute("SELECT kucoin_time, hora_ns FROM market.feed_marks").fetchone()
    assert mark == (str(exact // 1_000_000), str(exact))
    books = jefe.execute("SELECT depth, published_at FROM market.feed_books").fetchall()
    assert books == [(5, micros)]
    promised = jefe.execute(
        "SELECT l50 FROM market.feed_coverage WHERE kind = 'abierta'"
    ).fetchall()
    assert promised == [(False,)]


# --- what the base refuses --------------------------------------------------------------------


def test_a_base_says_of_which_exchange_it_is(
    ingest: psycopg.Connection, jefe: psycopg.Connection, connect: Connect
) -> None:
    conexion.check_exchange(ingest, "kraken")
    assert jefe.execute("SELECT name, book_levels FROM market.exchange").fetchone() == (
        "kraken",
        10,
    )
    with rechaza("KR11", conexion.ForeignDatabase, "'kraken', not of 'kucoin'"):
        conexion.check_exchange(ingest, "kucoin")
    with connect("kbot_ingest") as kucoin:
        conexion.check_exchange(kucoin, "kucoin")
        with rechaza("KR11", conexion.ForeignDatabase, "'kucoin', not of 'kraken'"):
            conexion.check_exchange(kucoin, "kraken")
    for change in (
        "UPDATE market.exchange SET name = 'kucoin', book_levels = 50",
        "DELETE FROM market.exchange",
        "TRUNCATE market.exchange",
    ):
        with rechaza("KR2", psycopg.errors.RaiseException, "insert-only"):
            jefe.execute(change)
    with rechaza("KR2", psycopg.errors.UniqueViolation):
        jefe.execute("INSERT INTO market.exchange (name, book_levels) VALUES ('kucoin', 50)")


def test_the_tools_of_the_copies_can_see_whose_base_it_is(base: str, connect: Connect) -> None:
    """02 §7.11.2: before they act, and with no other right on it."""
    for role in ("kbot_ingest", "kbot_archive", "kbot_retire", "kbot_upload", "kbot_backup"):
        for dbname, name in ((base, "kraken"), ("kbot", "kucoin")):
            with connect(role, dbname=dbname) as conn:
                conexion.check_exchange(conn, name)
                with rechaza("KR2", psycopg.errors.InsufficientPrivilege):
                    conn.execute("INSERT INTO market.exchange (name, book_levels) VALUES ('x', 5)")
    with (
        connect("kbot_news", dbname=base) as conn,
        rechaza("KR2", psycopg.errors.InsufficientPrivilege),
    ):
        conexion.check_exchange(conn, "kraken")


def test_each_service_starts_only_with_its_own_base(
    base: str, pghost: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KR11: before it asks its exchange for anything."""
    started: list[str] = []

    async def run(self: Recorder, _stop: asyncio.Event) -> None:
        started.append(self.reglas.exchange)

    monkeypatch.setattr(Recorder, "run", run)
    dsn = f"host={pghost} user=kbot_ingest dbname="
    options = argparse.Namespace(sink="db", minutes=0)
    for own, foreign, name, start in (
        (base, "kbot", "KBOT_KRAKEN_DSN", lambda: entrada_kraken._main(0)),
        ("kbot", base, "KBOT_INGEST_DSN", lambda: entrada_kucoin._main(options)),
    ):
        monkeypatch.setenv(name, dsn + foreign)
        with rechaza("KR11", conexion.ForeignDatabase, "the database is of"):
            asyncio.run(start())
        assert started == []
        monkeypatch.setenv(name, dsn + own)
        asyncio.run(start())
        assert started == ["kraken" if own == base else "kucoin"]
        started.clear()


# Which evidence each series may have, with its samples and its flow (KR8, 02 §7.10.6).
PUEDE = {
    ("mark", "construida_flujo", 60, "S1"),
    ("index", "construida_flujo", 60, "S1"),
    ("index", "reconstruida_classic", 60, None),
    ("mark", "segundos_exchange", 60, None),
    ("index", "vela_exchange", None, None),
}


@pytest.mark.parametrize("series", ["mark", "index"])
@pytest.mark.parametrize("flow", [None, "S1", "S2"])
@pytest.mark.parametrize("samples", [None, 0, 59, 60])
def test_the_evidence_of_an_own_candle_is_one_of_five(
    jefe: psycopg.Connection, series: str, samples: int | None, flow: str | None
) -> None:
    jefe.execute(
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " VALUES ('FUTURES', 'PFXBTUSD', 'mark-price', %s, %s, 60, 0, 0, 0)",
        (T0, flow or "S1"),
    )
    for evidence in (
        "vela_cruzada_consistente",
        "vela_cruzada_discrepante",
        "vela_rest_suficiente",
        "construida_flujo",
        "reconstruida_classic",
        "segundos_exchange",
        "vela_exchange",
        "otra",
    ):
        may = (series, evidence, samples, flow) in PUEDE
        try:
            with jefe.transaction(force_rollback=True):
                jefe.execute(
                    "INSERT INTO market.candles (series, market, symbol, open_time, open, high,"
                    " low, close, state, evidence, samples, flow_channel, flow_state) VALUES"
                    " (%s, 'FUTURES', 'PFXBTUSD', %s, 1, 1, 1, 1, 'cerrada_propia', %s, %s, %s,"
                    " %s)",
                    (series, T0, evidence, samples, "mark-price" if flow else None, flow),
                )
        except psycopg.errors.CheckViolation:
            assert not may, (series, evidence, samples, flow)
        else:
            assert may, (series, evidence, samples, flow)


def test_the_two_times_of_a_mark_are_one(jefe: psycopg.Connection) -> None:
    """KR12, in the base: ``hora_ns`` is ``kucoin_time`` with its fraction."""
    for whole, fits in (
        (None, True),
        ("1798365600001000000", True),
        ("1798365600001999999", True),
        ("1798365600002000000", False),
        ("1798365600000999999", False),
        ("01798365600001000000", False),
        ("1798365600001000000.5", False),
        ("", False),
    ):
        row = jefe.execute(
            "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint AS c"
            " WHERE c.conname = 'feed_marks_hora_ns_check'"
            " AND c.conrelid = 'market.feed_marks'::regclass"
        ).fetchone()
        assert row is not None
        condition = row[0].removeprefix("CHECK ")
        try:
            said = jefe.execute(
                f"SELECT coalesce({condition}, true)"
                " FROM (SELECT %s::text AS hora_ns, '1798365600001'::text AS kucoin_time) AS m",
                (whole,),
            ).fetchone()
        except psycopg.errors.InvalidTextRepresentation:
            said = (False,)
        assert said == (fits,), whole


def test_nothing_of_kucoin_starts_here(ingest: psycopg.Connection) -> None:
    """02 §7.10.8: neither the lists of the quiet minutes nor the capture of the fees."""
    run = grabador.GrabadorKraken(AlmacenDB(ingest))
    assert run._start_quiet(run._clock) is None  # type: ignore[arg-type]
    assert run._start_fees(asyncio.Event(), run._clock) is None  # type: ignore[arg-type]
    assert nombre("PFXBTUSD") == BTC


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_extraction_of_the_calibration_reads_this_base(
    base: str, connect: Connect, tmp_path: Path
) -> None:
    """The queries that ``extraer_kraken.sh`` makes (§7.12.6), as it runs them: with a contract in
    the universe, its opening is that of Kraken's answer."""
    script = (RAIZ / "tools" / "calibracion" / "extraer_kraken.sh").as_posix()
    made = f'source "{script}"; window 2026-12-25 k1; queries "{tmp_path.as_posix()}"'
    subprocess.run(["bash", "-c", made], check=True, capture_output=True, timeout=60)
    with connect("postgres", dbname=base, autocommit=False) as conn:
        at = datetime(2027, 1, 7, tzinfo=UTC)
        conn.execute("SET TIME ZONE 'UTC'")
        conn.execute(
            "INSERT INTO market.instruments (market, symbol, observed_at, base_currency,"
            " quote_currency, settle_currency, tick_size, quantity_step, multiplier,"
            " trading_status, is_trading, raw)"
            " VALUES ('FUTURES', 'PFXBTUSD', %s, 'BTC', 'USD', 'USD', 1, 0.0001, 1, 'Open',"
            " true, %s)",
            (at, json.dumps({"openingDate": "2022-03-22T13:15:36Z"})),
        )
        conn.execute(
            "INSERT INTO market.universe_snapshots (evaluated_at, market, symbol, rank,"
            " in_universe, l50_candidate, quote_volume_24h, criteria_version)"
            " VALUES (%s, 'FUTURES', 'PFXBTUSD', 1, true, true, 1, 'x')",
            (at,),
        )
        read = {}
        for path in tmp_path.rglob("*.sql"):
            text = path.read_text(encoding="utf-8").replace(":'dia'", "'2026-12-25'")
            code = "\n".join(x for x in text.splitlines() if not x.startswith("--"))
            with conn.cursor() as cursor, cursor.copy(code.rstrip().rstrip(";")) as copy:
                read[path.stem] = b"".join(bytes(b) for b in copy).decode().splitlines()
        conn.rollback()
    assert len(read) == 7 and read["comisiones"] == ["received_at,body_sha256,body"]
    assert len(read["universo"]) == 2 and read["universo"][1].startswith("2027-01-07")
    assert [row.rpartition(",")[2] for row in read["metadatos"][1:]] == ["2022-03-22T13:15:36Z"]
