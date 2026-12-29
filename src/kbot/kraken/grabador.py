"""The recorder of Kraken (02 §7.10): what ``Recorder`` asks KuCoin, asked here to Kraken.

It replaces only the methods that talk with the exchange, and a test says which ones they are. The
step of each second, the close of the days, the feed, the stops and the supervision are those of
``kbot.ingest.service``.

``Corriente`` is the connection with its translator: what Kraken sends goes in, and what the core
and the feed already read comes out. It also gives the books whose 100 ms end without any other
message (02 §7.10.5, point 5).

The candles, the marks and the index come from REST, and the funding from the ticker, or from the
public history for the hours in which nobody listened (F5K1-05). What is asked for a past that can
wait uses only what the requests of the minute leave free.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import structlog

from kbot.core.clock import Clock, SystemClock
from kbot.ingest.comisiones import Registro
from kbot.ingest.core import RECOVERY_HORIZON, CandleRequest, InstrumentSpec
from kbot.ingest.service import INDEX_ATTEMPTS, INDEX_DELAY, Recorder, Stream, _IndexTask
from kbot.ingest.silencios import Silencios
from kbot.kraken.almacen import HORA, Almacen, Distinta
from kbot.kraken.comisiones import ComisionesKraken
from kbot.kraken.referencia import (
    HORA_MS,
    DatoError,
    VelaRest,
    categorias_nuevas,
    decimales,
    ejecuciones,
    instrumento,
    lista,
    perpetuos,
    precios,
    tasas,
    tramos,
    turnover,
    universo,
    vela_index,
    vela_mark,
    velas,
)
from kbot.kraken.rest import KrakenError, Respuesta, Rest
from kbot.kraken.traductor import MARKET, Contrato, Salida, Salto, Tasa, Traductor, nombre
from kbot.kraken.ws import Conexion, suscripciones
from kbot.kucoin.ws import ConnectionPacer
from kbot.market.last_candles import STABILIZATION, CandleDecision, Ohlcv
from kbot.market.mark_candles import IndexMinute, OwnCandle
from kbot.market.reference import FundingRow, InstrumentRow
from kbot.market.reglas import KRAKEN
from kbot.market.timeutil import MINUTE, floor_to, to_milliseconds
from kbot.market.universe import UniverseEntry

log = structlog.get_logger("kbot.kraken")

DAY = timedelta(days=1)
PULSO_S = 0.05  # how often the books whose 100 ms ended are given
TASA_TRAS = timedelta(seconds=30)  # after the hour, its rate is written
PREVISTA_CADA = timedelta(minutes=10)
HISTORIA_CADA = timedelta(minutes=10)  # an hour that the history did not give, asked again
MINUTO_S = 60.0
INTENTOS_AL_ARRANCAR = 4
HISTORIA_POR_PASO = 2  # contracts whose rates are asked for in one step
LIBRE_PARA_HISTORIA = 3  # requests that have to be free, of the five of a second
PAGINA = 1000  # rows of a page of the history, at most
PAGINAS = 3  # of one question, at most: what does not fit is asked again
MINUTOS_DE_HISTORIA = 15  # of marks, one a second: a page
# While a request is waited for, the feed is not written: in any minute it waits this long at
# most, and less for what is of the past, whose pages have taken up to 9 s (measured on 27
# December 2026). What is left of it is the deadline of the next request, whole (F5K1-11), and what
# was not answered is asked for later.
ESPERA_S, ESPERA_HISTORIA_S = 40.0, 20.0


class Corriente:
    """The connection of Kraken, translated. ``change`` takes the contracts wanted from now on."""

    def __init__(
        self,
        contratos: list[Contrato],
        *,
        on_message: Callable[[dict[str, Any], datetime], None],
        on_state: Callable[[str, datetime, str], None],
        on_control: Callable[[dict[str, Any], datetime], None],
        on_jump: Callable[[Salto, datetime], None],
        pacer: ConnectionPacer,
        clock: Clock | None = None,
    ) -> None:
        self.traductor = Traductor(contratos)
        self._on_message = on_message
        self._on_state = on_state
        self._on_jump = on_jump
        self._clock = clock or SystemClock()
        self.anomalias = 0
        self.retrocesos = 0
        self._conexion = Conexion(
            suscripciones(contratos),
            on_message=self.recibe,
            on_state=self.estado,
            on_control=on_control,
            pacer=pacer,
            wall_clock=self._clock,
        )

    def change(self, subscriptions: list[Contrato]) -> None:
        self.traductor.contratos(subscriptions)
        self._conexion.cambia(suscripciones(subscriptions))

    def recibe(self, message: dict[str, Any], at: datetime) -> None:
        self._da(self.traductor.mensaje(message, at), at)

    def pulso(self, now: datetime) -> None:
        """The books whose 100 ms have ended."""
        self._da(self.traductor.pendientes(now), now)

    def cierre(self, vela: VelaRest, symbol: str) -> None:
        """An official candle: the price at which the next one opens (02 §7.10.4)."""
        self._da(self.traductor.cierre(symbol, vela.minuto, vela.close), self._clock.now())

    async def run(self, stop: asyncio.Event) -> None:
        """The connection and the pulse of its books: if one of them ends by itself, so does the
        stream, and the recorder with it (``_supervise``)."""
        tasks = {
            asyncio.create_task(self._conexion.run(stop)),
            asyncio.create_task(self._pulso(stop)),
        }
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                done, _ = await asyncio.wait(tasks)
            for task in done:
                task.result()
            if not stop.is_set():
                raise RuntimeError("a half of the stream ended by itself")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _pulso(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            self.pulso(self._clock.now())
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=PULSO_S)

    def estado(self, state: str, at: datetime, detail: str) -> None:
        if state == "disconnected":
            self.traductor.conexion()  # no book is known until the snapshot of the next one
        self._on_state(state, at, detail)

    def _da(self, out: Salida, at: datetime) -> None:
        for salto in out.saltos:
            log.warning(
                "trades_lost",
                symbol=salto.symbol,
                trades=salto.perdidas,
                since=salto.desde.isoformat(),
                until=salto.hasta.isoformat(),
            )
            self._on_jump(salto, at)
        for message in out.mensajes:
            self._on_message(message, at)
        if out.repetir:
            log.warning("book_asked_again", contracts=out.repetir)
            self._conexion.repite(out.repetir)
        if out.anomalias:
            self.anomalias += len(out.anomalias)
            log.warning("message_unusable", why=out.anomalias[:3], total=self.anomalias)
        self.retrocesos += out.retrocesos


@dataclass
class _Historia:
    """What is still to be asked of the history of the rates of a contract."""

    horas: set[datetime]  # without their rate
    previas: set[datetime] = field(default_factory=set)  # from before it was in the universe
    dia: datetime | None = None  # whose rates are to be compared with it
    desde: datetime | None = None  # not asked before


class GrabadorKraken(Recorder):
    reglas = KRAKEN
    index_minutes = MINUTOS_DE_HISTORIA

    def __init__(
        self,
        sink: Almacen,
        *,
        rest: Rest | None = None,
        reloj: Callable[[], float] = time.monotonic,
        comisiones: Registro | None = None,
        dias_previos: int = 0,
    ) -> None:
        super().__init__(sink, comisiones=comisiones)
        self._dias_previos = dias_previos  # of rates, of each contract that comes in (§7.12.6)
        self._con_previas: set[str] = set()  # the contracts of now, already looked at
        self._reloj = reloj  # that of the pauses of ``RestRateLimiter``
        self._almacen = sink
        self._kraken = rest
        self._corriente: Corriente | None = None
        self._decimales: dict[str, tuple[int, int]] = {}  # of the price and of the size
        self._historia: dict[str, _Historia] = {}
        self._mirar_historia = False  # whether to look again for the hours without a rate
        self._hora_escrita: dict[str, datetime] = {}  # the last hour whose rate is written
        self._hora_vista: datetime | None = None  # the last hour that began
        self._siguiente_prevista: dict[str, datetime] = {}  # by contract
        self._comparado: datetime | None = None  # the last day compared with the history
        self._esperas: deque[tuple[float, float]] = deque()  # when each one ended, and how long
        self._aviso = -MINUTO_S  # when it was last told that something was left for later

    # --- REST ------------------------------------------------------------------------------

    def _open_rest(self) -> None:
        if self._kraken is None:
            self._kraken = Rest()

    async def _close_rest(self) -> None:
        if self._kraken is not None:
            await self._kraken.aclose()

    async def _pide(
        self, ruta: str, *, tope: float = ESPERA_S, intentos: int = 1, **options: Any
    ) -> Respuesta | None:
        """An answer, or None: a request that failed, that was not sent or that was cut says
        nothing, and whoever asked tries again later. It is not sent while Kraken is left alone
        after a refusal, nor once the last minute was spent waiting for answers; and it is cut
        when the wait of the last minute, its own included, gets to ``tope``. At the start, with
        more than one try, nothing is recorded yet and nobody waits for this step: no limit."""
        if self._kraken is None:
            raise RuntimeError("the recorder has not started")
        now = self._reloj()
        while self._esperas and now - self._esperas[0][0] >= MINUTO_S:
            self._esperas.popleft()
        starts = intentos > 1
        refused = not starts and self._kraken.limitador.blocked_until > now
        left = tope - sum(waited for _, waited in self._esperas)
        if not starts and (refused or left <= 0):
            if now - self._aviso >= MINUTO_S:
                self._aviso = now
                log.warning("rest_left_for_later", route=ruta, refused=refused)
            return None
        try:
            async with asyncio.timeout(None if starts else left):
                return await self._kraken.pide(ruta, intentos=intentos, **options)
        except (KrakenError, httpx.HTTPError, TimeoutError) as exc:
            log.warning("rest_error", route=ruta, error=f"{type(exc).__name__}: {exc}"[:300])
            return None
        finally:
            if not starts:
                ended = self._reloj()
                self._esperas.append((ended, ended - now))

    async def _lee[T](
        self, ruta: str, lee: Callable[[Mapping[str, Any]], T], **options: Any
    ) -> T | None:
        """What ``lee`` finds in an answer, or None if there is none that can be read."""
        answer = await self._pide(ruta, **options)
        if answer is None:
            return None
        try:
            return lee(answer.datos)
        except DatoError as exc:
            log.warning("rest_unreadable", route=ruta, error=str(exc)[:300])
            return None

    async def _paginas[T](
        self,
        ruta: str,
        lee: Callable[[Mapping[str, Any]], list[T]],
        symbol: str,
        desde: datetime,
        hasta: datetime,
        hora: Callable[[T], int],
        tope: float = ESPERA_S,
    ) -> tuple[list[T], datetime] | None:
        """The rows of the history between two instants, oldest first, and until when they are all
        there: ``hasta``, or the last row given, if there are more pages than ``PAGINAS`` or
        one of them failed. None if there is nothing."""
        found: list[T] = []
        params: dict[str, str | int] = {
            "since": to_milliseconds(desde) - 1,
            "before": to_milliseconds(hasta) + 1,
            "count": PAGINA,
            "sort": "asc",
        }
        for _ in range(PAGINAS):
            answer = await self._pide(ruta, tope=tope, symbol=nombre(symbol), params=params)
            if answer is None:
                break
            try:
                rows = lee(answer.datos)
            except DatoError as exc:
                log.warning("rest_unreadable", route=ruta, error=str(exc)[:300])
                break
            found += rows
            token = answer.datos.get("continuationToken")
            if not rows or not isinstance(token, str) or not token:
                return found, hasta
            params["continuationToken"] = token
        if not found:
            return None
        last = max(hora(row) for row in found)
        return found, desde + timedelta(milliseconds=last - to_milliseconds(desde))

    # --- the last candle -------------------------------------------------------------------

    async def _open_own_candles(self, now: datetime) -> None:
        """The first candle of a contract since the start opens at the close of the minute
        before, which nobody here received: its official candle says it (02 §7.10.4). It is
        asked for until some time after the minute ends, and then it is left."""
        if self._corriente is None:
            return
        for symbol, before in self._corriente.traductor.esperan():
            if not before + MINUTE + STABILIZATION <= now < before + 3 * MINUTE:
                continue
            second = to_milliseconds(before) // 1000
            given = await self._lee(
                "velas.trade", velas, symbol=nombre(symbol), params={"from": second, "to": second}
            )
            for vela in given or []:
                self._corriente.cierre(vela, symbol)

    async def _decide_candles(self, request: CandleRequest, now: datetime) -> list[CandleDecision]:
        """The official candles of the minutes that wait (02 §7.10.6). Kraken does not give their
        turnover: it is that of the own candle if both have the same volume, or the sum of the
        public trades of the minute, if it has the volume of the candle. Without either of them
        the minute has no answer yet."""
        core = self._require_core()
        first, last = to_milliseconds(request.first), to_milliseconds(request.last)
        given = await self._lee(
            "velas.trade",
            velas,
            symbol=nombre(request.symbol),
            params={"from": first // 1000, "to": last // 1000},
        )
        if given is None:
            return core.apply_rest_candles(request, None, now)
        found = [v for v in given if request.first <= v.minuto <= request.last]
        amounts: dict[datetime, Decimal] = {}
        for vela in found:
            if self._corriente is not None:
                self._corriente.cierre(vela, request.symbol)
            own = core.own_candle(MARKET, request.symbol, vela.minuto)
            if vela.volume == 0:
                amounts[vela.minuto] = Decimal(0)
            elif own is not None and own.volume == vela.volume:
                amounts[vela.minuto] = own.turnover
        await self._suma(request.symbol, [v for v in found if v.minuto not in amounts], amounts)
        rows: list[Ohlcv] = [v.ohlcv(amounts[v.minuto]) for v in found if v.minuto in amounts]
        unanswered = frozenset(v.minuto for v in found if v.minuto not in amounts)
        return core.apply_rest_candles(request, rows, now, unanswered)

    async def _suma(
        self, symbol: str, faltan: list[VelaRest], amounts: dict[datetime, Decimal]
    ) -> None:
        """The turnover of these candles by the public trades of their minutes, asked together."""
        if not faltan:
            return
        since, until = faltan[0].minuto, faltan[-1].minuto + MINUTE
        pages = await self._paginas(
            "ejecuciones", ejecuciones, symbol, since, until, lambda row: row[1], ESPERA_HISTORIA_S
        )
        if pages is None:
            return
        trades, whole = pages
        for vela in faltan:
            if vela.minuto + MINUTE > whole:
                break
            total = turnover(vela, trades)
            if total is None:
                log.warning("turnover_unknown", symbol=symbol, minute=vela.minuto.isoformat())
            else:
                amounts[vela.minuto] = total

    # --- the mark and the index ------------------------------------------------------------

    async def _rebuild_chunk(self, chunk: list[_IndexTask], now: datetime) -> None:
        """The mark of each minute, from the seconds of the history (KR7), and its index, from
        its candle. The index is written once its mark is, or once nobody asks for it again: so
        what is still to be asked is what has no index, as with KuCoin. Here every minute comes
        this way, so one that Kraken did not answer waits for as long as a candle does."""
        symbol = chunk[0].rebuild.symbol
        first, last = chunk[0].rebuild.minute, chunk[-1].rebuild.minute
        pages = await self._paginas(
            "precios", precios, symbol, first, last + MINUTE, lambda row: row[0]
        )
        given = await self._lee(
            "velas.spot",
            velas,
            symbol=nombre(symbol),
            params={"from": to_milliseconds(first) // 1000, "to": to_milliseconds(last) // 1000},
        )
        index_of = {v.minuto: vela_index(symbol, v) for v in given or []}
        candles: list[OwnCandle] = []
        exhausted: list[tuple[IndexMinute, int]] = []
        for task in chunk:
            minute = task.rebuild.minute
            whole = pages is not None and minute + MINUTE <= pages[1]
            mark = vela_mark(symbol, minute, pages[0]) if pages is not None and whole else None
            index = index_of.get(minute)
            if mark is not None:
                candles.append(mark)
            if mark is not None and index is not None:
                candles.append(index)
                del self._index[(symbol, minute)]
                continue
            task.due = now + INDEX_DELAY
            if not (whole and given is not None):  # no answer yet: it is not an attempt
                if now - minute >= RECOVERY_HORIZON:
                    del self._index[(symbol, minute)]
                    log.warning("minute_unanswered", symbol=symbol, minute=minute.isoformat())
                continue
            task.attempts += 1
            if task.attempts < INDEX_ATTEMPTS:
                continue
            del self._index[(symbol, minute)]
            log.warning(
                "minute_without_candle",
                symbol=symbol,
                minute=minute.isoformat(),
                mark=mark is not None,
                index=index is not None,
            )
            if index is not None:
                candles.append(index)
            else:
                exhausted.append(
                    (IndexMinute(symbol, minute, task.rebuild.flow_state), task.attempts)
                )
        if candles:
            await self._db(self.sink.write_index_candles, candles)
        if exhausted:
            await self._db(self.sink.write_exhausted_index, exhausted)

    # --- the funding -----------------------------------------------------------------------

    async def _funding(self, now: datetime) -> None:
        """The rate in force, from 30 s after its hour, by the ticker that already says when it
        ends; the prediction, every 10 minutes; and the hours that nobody wrote, by the public
        history (KR9)."""
        hour = floor_to(now, HORA)
        if self._hora_vista != hour and now >= hour + TASA_TRAS:
            self._hora_vista, self._mirar_historia = hour, True
        rates = [] if self._corriente is None else self._corriente.traductor.tasas()
        current = [t for t in rates if t.desde == hour]
        if now >= hour + TASA_TRAS:
            due = [t for t in current if self._hora_escrita.get(t.symbol) != hour]
            if due:
                await self._escribe([_liquidada(t.symbol, hour, t.valor, "vigente") for t in due])
                self._hora_escrita.update({t.symbol: hour for t in due})
        rows = [
            _prevista(t)
            for t in current
            if t.prevista is not None and now >= self._siguiente_prevista.get(t.symbol, now)
        ]
        if rows:
            await self._db(self.sink.write_funding, rows)
            self._siguiente_prevista |= {row.symbol: now + PREVISTA_CADA for row in rows}
        if self._mirar_historia:
            await self._que_falta(hour)
        await self._pide_historia(now)

    async def _escribe(self, rows: list[FundingRow]) -> None:
        for d in await self._db(self._almacen.escribe_tasas, rows):
            self._distinta(d)

    async def _que_falta(self, hour: datetime) -> None:
        """Which hours that ended have no rate: at the start, after each reconnection and at each
        hour. Once a day, the rates of the day before are compared with the history too."""
        missing = await self._db(self._almacen.horas_sin_tasa, hour)
        self._mirar_historia = False
        for symbol, hours in missing.items():
            self._historia.setdefault(symbol, _Historia(set())).horas |= set(hours)
        if self._dias_previos:
            await self._que_falta_de_antes(hour)
        day = floor_to(hour, DAY) - DAY
        if self._comparado != day:
            self._comparado = day
            for _, symbol in await self._db(self.sink.universe_members, day):
                self._historia.setdefault(symbol, _Historia(set())).dia = day

    async def _que_falta_de_antes(self, hour: datetime) -> None:
        """The hours without a rate of the days before, of the contracts that are new in the
        universe, or since the start: the risk looks at the last 30 days (02 §7.12.6)."""
        members = set() if self.core is None else {s.symbol for s in self.core.specs}
        since = hour - self._dias_previos * DAY
        for symbol in sorted(members - self._con_previas):
            stored = await self._db(self._almacen.tasas_guardadas, symbol, since, hour)
            hours = {since + k * HORA for k in range(24 * self._dias_previos)} - set(stored)
            if hours:
                self._historia.setdefault(symbol, _Historia(set())).previas |= hours
        self._con_previas = members

    async def _pide_historia(self, now: datetime) -> None:
        due = [s for s, h in self._historia.items() if h.desde is None or h.desde <= now]
        for symbol in sorted(due)[:HISTORIA_POR_PASO]:
            if self._kraken is None or self._kraken.limitador.room() < LIBRE_PARA_HISTORIA:
                return  # the current minutes come first
            asked = self._historia[symbol]
            given = await self._lee(
                "funding", tasas, tope=ESPERA_HISTORIA_S, params={"symbol": nombre(symbol)}
            )
            asked.desde = now + HISTORIA_CADA
            if given is None:
                continue
            found = sorted(h for h in asked.horas | asked.previas if h in given)
            await self._escribe([_liquidada(symbol, h, str(given[h]), "historia") for h in found])
            asked.horas -= set(found)
            asked.previas = set()  # the ones it lacks are from before the contract
            if asked.dia is not None:
                await self._compara(symbol, asked.dia, given)
                asked.dia = None
            if not asked.horas:
                del self._historia[symbol]

    async def _compara(self, symbol: str, day: datetime, given: Mapping[datetime, Decimal]) -> None:
        stored = await self._db(self._almacen.tasas_guardadas, symbol, day, day + DAY)
        for hour, rate in sorted(stored.items()):
            if hour not in given:
                log.warning("funding_not_in_history", symbol=symbol, hour=hour.isoformat())
            elif given[hour] != rate:
                self._distinta(Distinta(symbol, hour, rate, given[hour]))

    def _distinta(self, d: Distinta) -> None:
        log.error(
            "funding_differs",
            symbol=d.symbol,
            hour=d.hora.isoformat(),
            stored=str(d.guardada),
            given=str(d.dada),
        )

    # --- the universe and the contracts ----------------------------------------------------

    async def _listings(self) -> dict[str, tuple[list[Any], list[Any]]]:
        # At the start nothing waits for this step, and without them there is no recorder.
        tries = 1 if self.core is not None else INTENTOS_AL_ARRANCAR
        contracts = await self._lee(
            "instruments", lambda d: lista(d, "instruments"), intentos=tries
        )
        tickers = await self._lee("tickers", lambda d: lista(d, "tickers"), intentos=tries)
        return {MARKET: (list(contracts or []), list(tickers or []))}

    @staticmethod
    def _evaluate(
        listings: Mapping[str, tuple[list[Any], list[Any]]], *, evaluated_at: datetime
    ) -> list[UniverseEntry]:
        contracts, tickers = listings[MARKET]
        known = perpetuos(contracts)
        for category, symbols in categorias_nuevas(known).items():
            log.warning("category_unknown", category=category, contracts=symbols[:20])
        return universo(known, tickers, evaluated_at=evaluated_at)

    async def _reference(
        self,
        entries: list[UniverseEntry],
        listings: Mapping[str, tuple[list[Any], list[Any]]],
        now: datetime,
        needed: frozenset[tuple[str, str]] = frozenset(),
    ) -> list[InstrumentSpec]:
        """Store the contracts of the members, and of those ``needed`` out of the universe, with
        their margins, and return what to record. One that cannot be read is left out."""
        known = perpetuos(listings[MARKET][0])
        wanted = {
            e.symbol: e.l50_candidate and e.in_universe
            for e in entries
            if e.in_universe or (e.market, e.symbol) in needed
        }
        wanted |= {s: False for _, s in needed if s not in wanted}
        rows: list[InstrumentRow] = []
        specs: list[InstrumentSpec] = []
        for symbol, l50 in wanted.items():
            row = instrumento(symbol, known[symbol]) if symbol in known else None
            if row is None:
                log.warning("member_without_reference", market=MARKET, symbol=symbol)
                continue
            rows.append(row)
            self._decimales[symbol] = (decimales(row.tick_size), decimales(row.quantity_step))
            self._index_symbols[symbol] = symbol
            specs.append(
                InstrumentSpec(
                    market=MARKET,
                    symbol=symbol,
                    tick_size=row.tick_size,
                    multiplier=row.multiplier,
                    l50=l50,
                    index_symbol=symbol,
                )
            )
        await self._db(self.sink.write_instruments, rows, now)
        for spec in specs:
            tiers = tramos(spec.symbol, known[spec.symbol])
            if tiers is None:
                log.warning("without_margin_tiers", symbol=spec.symbol)
            else:
                await self._db(self.sink.write_risk_tiers, spec.symbol, tiers, now)
        return specs

    # --- the connection --------------------------------------------------------------------

    def _subscriptions(self, market: str) -> list[Any]:
        return [
            Contrato(s.symbol, *self._decimales[s.symbol], s.l50)
            for s in self._require_core().specs
            if s.market == market
        ]

    def _connect(self, market: str, subscriptions: list[Any], pacer: ConnectionPacer) -> Stream:
        self._corriente = Corriente(
            subscriptions,
            on_message=lambda message, at: self._on_message(market, message, at),
            on_state=lambda state, at, detail: self._estado(market, state, at, detail),
            on_control=lambda _message, at: self._on_control(market, at),
            on_jump=self._salto,
            pacer=pacer,
            clock=self._clock,
        )
        return self._corriente

    def _estado(self, market: str, state: str, at: datetime, detail: str) -> None:
        self._on_state(market, state, at, detail)
        if state == "connected":  # an hour may have passed without anybody listening
            self._mirar_historia = True

    def _salto(self, salto: Salto, at: datetime) -> None:
        self._require_core().on_jump(MARKET, salto.symbol, salto.desde, salto.hasta, at)

    def _start_fees(self, stop: asyncio.Event, clock: Clock) -> asyncio.Task[None] | None:
        if self._comisiones is None or self._kraken is None:
            return None
        return asyncio.create_task(
            ComisionesKraken(self._kraken, self._comisiones, clock).run(stop)
        )

    def _start_quiet(self, clock: Clock) -> Silencios | None:
        return None  # a minute without trades has its candle of volume 0 (02 §7.10.8)


def _liquidada(symbol: str, hour: datetime, rate: str, origen: str) -> FundingRow:
    return FundingRow(
        symbol=symbol,
        kind="liquidado",
        funding_time=hour,
        observed_at=hour,
        rate=Decimal(rate),
        granularity_ms=HORA_MS,
        rate_cap=None,
        rate_floor=None,
        origen=origen,
    )


def _prevista(tasa: Tasa) -> FundingRow:
    return FundingRow(
        symbol=tasa.symbol,
        kind="previsto",
        funding_time=tasa.desde + HORA,
        observed_at=tasa.recibida,
        rate=Decimal(tasa.prevista or "0"),
        granularity_ms=HORA_MS,
        rate_cap=None,
        rate_floor=None,
    )
