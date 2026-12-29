"""Where the recorder writes: PostgreSQL in production, memory in tests, files on a PC.

``DatabaseSink`` is the only one that matters for the data (02 §3.8). ``MemorySink`` keeps
everything in lists for the tests. ``FileSink`` writes JSON lines so the recorder can run
against the real KuCoin on a PC without PostgreSQL (the owner's PC has none) and its
output can be checked.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import psycopg

from kbot.ingest import alimento_db
from kbot.ingest.alimento import Alta, Lote
from kbot.ingest.alimento import Operacion as FeedTrade
from kbot.ingest.alimento_db import Inicio
from kbot.ingest.contraste import Cobertura, Comprobacion, LoteEscrito, Vela, comprobar, corte
from kbot.ingest.core import InstrumentSpec, ResumePoints, TickOutput
from kbot.ingest.silencios import Minuto, Prueba
from kbot.market import store
from kbot.market.gaps import covered_until
from kbot.market.last_candles import (
    CandleDecision,
    FlowMinute,
    KeptEvidence,
    LateEvidence,
    LateTrade,
    LateWsCandle,
    LateWsRepeat,
    LateWsTrading,
    Ohlcv,
    PendingCandle,
    candle_kind,
    trade_changes,
)
from kbot.market.mark_candles import FlowState, IndexMinute, OwnCandle
from kbot.market.reference import FundingRow, InstrumentRow, RiskTierRow
from kbot.market.reglas import KUCOIN, Reglas
from kbot.market.timeutil import floor_to
from kbot.market.universe import UniverseEntry


class Sink(Protocol):
    def resume_points(self, specs: Iterable[InstrumentSpec]) -> ResumePoints: ...
    def stop_gap_starts(self, resume: ResumePoints) -> ResumePoints: ...
    def pending_candles(self, since: datetime) -> list[PendingCandle]: ...
    def pending_index_rebuilds(self, since: datetime) -> list[IndexMinute]: ...
    def unclosed_days(self, since: datetime, before: datetime) -> list[datetime]: ...
    def load_universe(self, day: datetime) -> list[UniverseEntry]: ...
    def universe_members(self, day: datetime) -> set[tuple[str, str]]: ...
    def traded_instruments(self, start: datetime, end: datetime) -> set[tuple[str, str]]: ...
    def write_universe(self, entries: list[UniverseEntry]) -> None: ...
    def write_instruments(self, rows: list[InstrumentRow], observed_at: datetime) -> int: ...
    def write_risk_tiers(
        self, symbol: str, tiers: list[RiskTierRow], observed_at: datetime
    ) -> bool: ...
    def write_funding(self, rows: list[FundingRow]) -> None: ...
    def write_tick(self, output: TickOutput) -> list[KeptEvidence]: ...
    def write_last_candles(self, decisions: list[CandleDecision]) -> None: ...
    def write_index_candles(self, candles: list[OwnCandle]) -> None: ...
    def write_exhausted_index(self, minutes: list[tuple[IndexMinute, int]]) -> None: ...
    def day_is_closed(self, market: str, symbol: str, day: datetime) -> bool: ...
    def close_day(self, market: str, symbol: str, day: datetime) -> int: ...
    def feed_start(self) -> Inicio: ...
    def promised_l50(self, moment: datetime) -> set[tuple[str, str]]: ...
    def feed_interest(self) -> tuple[list[Alta], list[int]]: ...
    def write_feed(self, lote: Lote) -> bool: ...
    def feed_check_candidates(
        self, since: datetime, skip: frozenset[tuple[str, str, datetime]], n: int
    ) -> list[Vela]: ...
    def check_feed_minute(self, vela: Vela) -> str: ...
    def quiet_candidates(
        self, since: datetime, until: datetime, skip: frozenset[Minuto]
    ) -> list[Minuto]: ...
    def record_quiet(self, prueba: Prueba) -> dict[str, str]: ...


def write_tick_to(conn: psycopg.Connection, output: TickOutput) -> list[KeptEvidence]:
    """One tick, in the order the foreign keys need: flows, then the WebSocket and own
    candles that point at them, then depth (slot status before metrics and snapshots)
    and gaps, and last the late evidence (its slots and minutes were written before).
    Returns the late evidence of the minutes that was kept."""
    with conn.transaction():
        store.write_flow(conn, output.flows)
        store.write_ws_candles(conn, output.ws_candles)
        store.write_own_candles(conn, "FUTURES", output.own_candles)
        store.write_depth(conn, output.slots, output.minute_snapshots, output.gaps)
        store.write_late_books(conn, output.late_books)
        return store.write_late_minutes(conn, output.late_minutes)


class DatabaseSink:
    """PostgreSQL as kbot_ingest: SELECT and INSERT only (02 §9)."""

    def __init__(self, conn: psycopg.Connection, reglas: Reglas = KUCOIN) -> None:
        self.conn = conn
        self.reglas = reglas  # those of the check of a minute

    def resume_points(self, specs: Iterable[InstrumentSpec]) -> ResumePoints:
        points: dict[tuple[str, str, str], datetime | None] = {}
        for spec in specs:
            for channel in spec.channels():
                if channel.startswith("obu"):
                    depth = int(channel.removeprefix("obu"))
                    value = store.resume_point(self.conn, spec.market, spec.symbol, depth)
                else:
                    value = store.flow_resume_point(self.conn, spec.market, spec.symbol, channel)
                points[(spec.market, spec.symbol, channel)] = value
        return points

    def stop_gap_starts(self, resume: ResumePoints) -> ResumePoints:
        """Per channel, where the gap of the stop begins: its resume point, moved past the
        gaps already written that cover it (``gaps.covered_until``)."""
        return {
            key: None
            if point is None
            else covered_until(point, store.gaps_ending_after(self.conn, *key, point))
            for key, point in resume.items()
        }

    def pending_candles(self, since: datetime) -> list[PendingCandle]:
        return store.pending_candles(self.conn, since)

    def pending_index_rebuilds(self, since: datetime) -> list[IndexMinute]:
        return store.pending_index_rebuilds(self.conn, since)

    def unclosed_days(self, since: datetime, before: datetime) -> list[datetime]:
        return store.unclosed_days(self.conn, since, before)

    def load_universe(self, day: datetime) -> list[UniverseEntry]:
        return store.load_universe(self.conn, day)

    def universe_members(self, day: datetime) -> set[tuple[str, str]]:
        return store.universe_members(self.conn, day)

    def traded_instruments(self, start: datetime, end: datetime) -> set[tuple[str, str]]:
        return store.traded_instruments(self.conn, start, end)

    def write_universe(self, entries: list[UniverseEntry]) -> None:
        store.write_universe(self.conn, entries)

    def write_instruments(self, rows: list[InstrumentRow], observed_at: datetime) -> int:
        return store.write_instruments(self.conn, rows, observed_at)

    def write_risk_tiers(
        self, symbol: str, tiers: list[RiskTierRow], observed_at: datetime
    ) -> bool:
        return store.write_risk_tiers(self.conn, symbol, tiers, observed_at)

    def write_funding(self, rows: list[FundingRow]) -> None:
        store.write_funding(self.conn, rows)

    def write_tick(self, output: TickOutput) -> list[KeptEvidence]:
        return write_tick_to(self.conn, output)

    def write_last_candles(self, decisions: list[CandleDecision]) -> None:
        store.write_last_candles(self.conn, decisions)

    def write_index_candles(self, candles: list[OwnCandle]) -> None:
        store.write_own_candles(self.conn, "FUTURES", candles)

    def write_exhausted_index(self, minutes: list[tuple[IndexMinute, int]]) -> None:
        store.write_exhausted_index(self.conn, minutes)

    def day_is_closed(self, market: str, symbol: str, day: datetime) -> bool:
        return store.day_is_closed(self.conn, market, symbol, day)

    def close_day(self, market: str, symbol: str, day: datetime) -> int:
        return store.close_day(self.conn, market, symbol, day)

    def feed_start(self) -> Inicio:
        return alimento_db.leer_inicio(self.conn)

    def promised_l50(self, moment: datetime) -> set[tuple[str, str]]:
        return alimento_db.prometidas(self.conn, moment)

    def feed_interest(self) -> tuple[list[Alta], list[int]]:
        return alimento_db.leer_interes(self.conn)

    def write_feed(self, lote: Lote) -> bool:
        return alimento_db.escribir_lote(self.conn, lote)

    def feed_check_candidates(
        self, since: datetime, skip: frozenset[tuple[str, str, datetime]], n: int
    ) -> list[Vela]:
        return alimento_db.por_contrastar(self.conn, since, skip, n, self.reglas)

    def check_feed_minute(self, vela: Vela) -> str:
        """``escrita``, ``igual`` or ``distinta`` (``alimento_db.escribir_comprobacion``),
        ``fuera`` for a minute left out (S29), ``sin_corte`` for one without its cut."""
        hecha = alimento_db.leer_comprobacion(self.conn, vela, self.reglas)
        if hecha is None:
            return "sin_corte"
        if hecha.resultado is None:
            return "fuera"
        return alimento_db.escribir_comprobacion(self.conn, hecha)

    def quiet_candidates(
        self, since: datetime, until: datetime, skip: frozenset[Minuto]
    ) -> list[Minuto]:
        return alimento_db.por_acreditar(self.conn, since, until, skip)

    def record_quiet(self, prueba: Prueba) -> dict[str, str]:
        """``acreditado``, ``ya`` or ``con_operaciones`` of each minute (``0009``)."""
        return alimento_db.acreditar(self.conn, prueba)


class MemorySink:
    """Everything in lists, for the tests. It answers like an empty database unless the
    test sets ``resume`` or ``universe``."""

    def __init__(self) -> None:
        self.resume: dict[tuple[str, str, str], datetime | None] = {}
        self.universe: list[UniverseEntry] = []
        self.instruments: list[InstrumentRow] = []
        self.risk_tiers: dict[str, list[RiskTierRow]] = {}
        self.funding: list[FundingRow] = []
        self.ticks: list[TickOutput] = []
        self.last_candles: list[CandleDecision] = []
        self.index_candles: list[OwnCandle] = []
        self.exhausted_index: list[tuple[IndexMinute, int]] = []
        self.closed_days: list[tuple[str, str, datetime]] = []
        # The late evidence kept, as ``store.write_late_minutes`` keeps it (same rules). The
        # rows of late_ws_candles are split: latest = true and latest = false (trading only).
        self.late_trades: list[LateTrade] = []
        self.late_ws_candles: list[LateWsCandle] = []
        self.late_ws_trading: list[LateWsCandle] = []
        self.late_ws_repeats: list[LateWsRepeat] = []
        # the feed (F5-E3c): its batches, and the interest a test sets
        self.feed_batches: list[Lote] = []
        self.feed_altas: list[Alta] = []
        self.feed_bajas: list[int] = []
        self.feed_candles: list[Vela] = []  # the REST candles of last the checks see
        self.feed_checks: dict[tuple[str, str, datetime], Comprobacion] = {}
        self.unexplained: list[Minuto] = []  # the covered minutes without trades of a test
        self.quiet: dict[Minuto, Prueba] = {}  # those already credited, with their list

    def resume_points(self, specs: Iterable[InstrumentSpec]) -> ResumePoints:
        return dict(self.resume)

    def stop_gap_starts(self, resume: ResumePoints) -> ResumePoints:
        """As the database answers, with the gaps written to this sink."""
        written = [g for tick in self.ticks for g in tick.gaps]
        return {
            key: None
            if point is None
            else covered_until(
                point,
                [
                    (g.start_at, g.end_at)
                    for g in written
                    if (g.market, g.symbol, g.channel) == key and g.end_at > point
                ],
            )
            for key, point in resume.items()
        }

    def _trade_flow(self, market: str, symbol: str, minute: datetime) -> FlowMinute | None:
        for tick in self.ticks:
            for flow in tick.flows:
                if flow.channel == "trade" and (flow.market, flow.symbol, flow.minute) == (
                    market,
                    symbol,
                    minute,
                ):
                    return flow
        return None

    def _ws_state(
        self, market: str, symbol: str, minute: datetime
    ) -> tuple[Ohlcv | None, datetime | None, bool]:
        """The latest WebSocket candle of the minute, the latest P seen (also of a candle
        sent again) and whether the WebSocket ever saw trading in it, as the database
        would say (``store._LATE_STATE``)."""
        key = (market, symbol, minute)
        in_time = [
            w
            for tick in self.ticks
            for w in tick.ws_candles
            if (w.market, w.symbol, w.candle.open_time) == key
        ]
        late = [c for c in self.late_ws_candles if (c.market, c.symbol, c.candle.open_time) == key]
        trading = [
            c for c in self.late_ws_trading if (c.market, c.symbol, c.candle.open_time) == key
        ]
        candles = [(w.published_at, w.candle) for w in in_time]
        candles += [(c.published_at, c.candle) for c in late]  # never a trading-only one
        seen = [published for published, _ in candles]
        seen += [c.published_at for c in trading]
        seen += [
            r.published_at for r in self.late_ws_repeats if (r.market, r.symbol, r.minute) == key
        ]
        active = (
            any(w.traded for w in in_time)
            or any(c.candle.volume > 0 for c in [*late, *trading])
            or key in {(t.market, t.symbol, t.minute) for t in self.late_trades}
        )
        latest = max(candles, key=lambda item: item[0])[1] if candles else None
        return latest, max(seen) if seen else None, active

    def _keep_late(self, item: LateEvidence) -> KeptEvidence | None:
        minute = item.minute if isinstance(item, LateTrade) else item.candle.open_time
        flow = self._trade_flow(item.market, item.symbol, minute)
        if flow is None:
            return None
        latest, max_published, active = self._ws_state(item.market, item.symbol, minute)
        if isinstance(item, LateTrade):
            if trade_changes(flow, active):  # also once per minute: then it is active
                self.late_trades.append(item)
                return item
            return None
        kind = candle_kind(flow, latest, max_published, active, item.candle, item.published_at)
        if kind == "candle":
            self.late_ws_candles.append(item)
            return item
        if kind == "trading":  # not newer: never the latest, but it shows trading
            self.late_ws_trading.append(item)
            return LateWsTrading(item.market, item.symbol, minute)
        if kind == "repeat":
            repeat = LateWsRepeat(
                item.market, item.symbol, minute, item.published_at, item.received_at
            )
            self.late_ws_repeats.append(repeat)
            return repeat
        return None

    def pending_candles(self, since: datetime) -> list[PendingCandle]:
        """What ``store.pending_candles`` finds, from the lists (same rules)."""
        decided = {(d.market, d.symbol, d.minute) for d in self.last_candles if d.has_candle}
        closed = set(self.closed_days)
        tick_size = {(row.market, row.symbol): row.tick_size for row in self.instruments}
        pending = []
        for tick in self.ticks:
            for flow in tick.flows:
                key = (flow.market, flow.symbol, flow.minute)
                if (
                    flow.channel != "trade"
                    or flow.minute < since
                    or key in decided
                    or (flow.market, flow.symbol, floor_to(flow.minute, _DAY)) in closed
                    or (flow.market, flow.symbol) not in tick_size
                ):
                    continue
                ws, _published, active = self._ws_state(*key)
                pending.append(
                    PendingCandle(flow, ws, tick_size[(flow.market, flow.symbol)], active=active)
                )
        return pending

    def unclosed_days(self, since: datetime, before: datetime) -> list[datetime]:
        """What ``store.unclosed_days`` finds, from the lists (same rules)."""
        closed = set(self.closed_days)
        days = {
            (f.market, f.symbol, floor_to(f.minute, _DAY))
            for t in self.ticks
            for f in t.flows
            if f.channel == "trade" and since <= f.minute < before
        }
        return sorted({day for market, symbol, day in days if (market, symbol, day) not in closed})

    def pending_index_rebuilds(self, since: datetime) -> list[IndexMinute]:
        """What ``store.pending_index_rebuilds`` finds, from the lists (same rules)."""
        done = {(c.symbol, c.open_time) for c in self.index_candles}
        done |= {(m.symbol, m.minute) for m, _ in self.exhausted_index}
        done |= {
            (c.symbol, c.open_time)
            for t in self.ticks
            for c in t.own_candles
            if c.series == "index"
        }
        return [
            IndexMinute(f.symbol, f.minute, f.flow_state)
            for t in self.ticks
            for f in t.flows
            if f.channel == "mark-price"
            and f.flow_state is not FlowState.S1
            and f.minute >= since
            and (f.symbol, f.minute) not in done
        ]

    def load_universe(self, day: datetime) -> list[UniverseEntry]:
        in_day = [e for e in self.universe if day <= e.evaluated_at < day + _DAY]
        if not in_day:
            return []
        latest = max(e.evaluated_at for e in in_day)
        return [e for e in in_day if e.evaluated_at == latest]

    def universe_members(self, day: datetime) -> set[tuple[str, str]]:
        before = [e.evaluated_at for e in self.universe if e.evaluated_at <= day]
        start = max(before) if before else day
        return {
            (e.market, e.symbol)
            for e in self.universe
            if e.in_universe and start <= e.evaluated_at < day + _DAY
        }

    def traded_instruments(self, start: datetime, end: datetime) -> set[tuple[str, str]]:
        return {
            (flow.market, flow.symbol)
            for tick in self.ticks
            for flow in tick.flows
            if flow.channel == "trade" and start <= flow.minute < end
        }

    def write_universe(self, entries: list[UniverseEntry]) -> None:
        self.universe += entries

    def write_instruments(self, rows: list[InstrumentRow], observed_at: datetime) -> int:
        self.instruments += rows
        return len(rows)

    def write_risk_tiers(
        self, symbol: str, tiers: list[RiskTierRow], observed_at: datetime
    ) -> bool:
        self.risk_tiers[symbol] = tiers
        return True

    def write_funding(self, rows: list[FundingRow]) -> None:
        self.funding += rows

    def write_tick(self, output: TickOutput) -> list[KeptEvidence]:
        if not output.is_empty():
            self.ticks.append(output)
        kept = []
        for item in output.late_minutes:  # after the rows they refer to, in arrival order
            stored = self._keep_late(item)
            if stored is not None:
                kept.append(stored)
        return kept

    def write_last_candles(self, decisions: list[CandleDecision]) -> None:
        self.last_candles += decisions

    def write_index_candles(self, candles: list[OwnCandle]) -> None:
        self.index_candles += candles

    def write_exhausted_index(self, minutes: list[tuple[IndexMinute, int]]) -> None:
        self.exhausted_index += minutes

    def day_is_closed(self, market: str, symbol: str, day: datetime) -> bool:
        return (market, symbol, day) in self.closed_days

    def close_day(self, market: str, symbol: str, day: datetime) -> int:
        self.closed_days.append((market, symbol, day))
        return 24 * 60

    def feed_start(self) -> Inicio:
        last = self.feed_batches[-1] if self.feed_batches else None
        answers = {(r.interest_id, r.kind) for b in self.feed_batches for r in b.cobertura}
        abiertas = tuple(
            a
            for a in self.feed_altas
            if (a.interest_id, "abierta") in answers and (a.interest_id, "cerrada") not in answers
        )
        last_down = {d.market: d for b in self.feed_batches for d in b.desconexiones}
        promise = {r.interest_id for b in self.feed_batches for r in b.cobertura if r.l50}
        return Inicio(
            ultimo_lote=last.batch_id if last else 0,
            marca=last.hasta if last else None,
            abiertas=abiertas,
            desconexiones=tuple(last_down.values()),
            prometen=frozenset(a.interest_id for a in abiertas if a.interest_id in promise),
        )

    def promised_l50(self, moment: datetime) -> set[tuple[str, str]]:
        """What ``alimento_db.prometidas`` finds, from the lists (same rules)."""
        before = [r for b in self.feed_batches if b.hasta < moment for r in b.cobertura]
        closed = {r.interest_id for r in before if r.kind == "cerrada"}
        return {
            (r.market, r.symbol)
            for r in before
            if r.kind == "abierta" and r.l50 and r.interest_id not in closed
        }

    def feed_interest(self) -> tuple[list[Alta], list[int]]:
        answers = {(r.interest_id, r.kind) for b in self.feed_batches for r in b.cobertura}
        altas = [
            a
            for a in self.feed_altas
            if (a.interest_id, "abierta") not in answers
            and (a.interest_id, "imposible") not in answers
        ]
        bajas = [
            i
            for i in self.feed_bajas
            if (i, "abierta") in answers and (i, "cerrada") not in answers
        ]
        return altas, bajas

    def write_feed(self, lote: Lote) -> bool:
        self.feed_batches.append(lote)
        return True

    def _check_inputs(
        self, vela: Vela
    ) -> tuple[
        list[LoteEscrito],
        list[Cobertura],
        list[tuple[datetime, datetime, int]],
        list[tuple[int, FeedTrade]],
    ]:
        """What ``alimento_db.leer_comprobacion`` reads for ``vela``, from the batches."""
        key = (vela.market, vela.symbol)
        b = self.feed_batches
        return (
            [LoteEscrito(x.batch_id, x.hasta, x.sha256, x.lost) for x in b],
            [
                Cobertura(x.batch_id, r.interest_id, r.kind, r.desde, r.hasta)
                for x in b
                for r in x.cobertura
                if (r.market, r.symbol) == key
            ],
            [
                (d.started_at, d.recibido, x.batch_id)
                for x in b
                for d in x.desconexiones
                if d.market == vela.market
            ],
            [(x.batch_id, o) for x in b for o in x.operaciones],
        )

    def feed_check_candidates(
        self, since: datetime, skip: frozenset[tuple[str, str, datetime]], n: int
    ) -> list[Vela]:
        """What ``alimento_db.por_contrastar`` finds, from ``feed_candles`` (same rules)."""
        pending = []
        for v in self.feed_candles:
            key = (v.market, v.symbol, v.minute)
            if v.minute < since or key in skip or key in self.feed_checks:
                continue
            lotes, cobertura, _, _ = self._check_inputs(v)
            if corte(v, lotes, cobertura) is not None:
                pending.append(v)
        return sorted(pending, key=lambda v: (v.minute, v.market, v.symbol))[:n]

    def check_feed_minute(self, vela: Vela) -> str:
        hecha = comprobar(vela, *self._check_inputs(vela))
        if hecha is None:
            return "sin_corte"
        if hecha.resultado is None:
            return "fuera"
        key = (vela.market, vela.symbol, vela.minute)
        there = self.feed_checks.get(key)
        if there is None:
            self.feed_checks[key] = hecha
            return "escrita"
        return "igual" if there == hecha else "distinta"

    def quiet_candidates(
        self, since: datetime, until: datetime, skip: frozenset[Minuto]
    ) -> list[Minuto]:
        return [
            k
            for k in self.unexplained
            if since <= k[2] <= until - _MINUTE and k not in skip and k not in self.quiet
        ]

    def record_quiet(self, prueba: Prueba) -> dict[str, str]:
        said = {}
        for minuto, _, _ in prueba.minutos:
            first = self.quiet.setdefault((prueba.market, prueba.symbol, minuto), prueba)
            said[minuto.isoformat()] = "acreditado" if first is prueba else "ya"
        return said


FEED_ALL_AFTER = timedelta(seconds=30)


class FileSink(MemorySink):
    """JSON lines in a folder, plus counters, for a run on a PC without PostgreSQL."""

    def __init__(self, folder: Path, *, feed_all: bool = False) -> None:
        super().__init__()
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self.counts: Counter[str] = Counter()
        # To measure the feed (02 §7.3.8): an alta of every instrument of the universe once
        # its streams have run FEED_ALL_AFTER, so that the whole universe is covered. One at
        # the first read finds an empty ring and is answered imposible (§7.3.3).
        self._feed_all = feed_all
        self._feed_all_at: datetime | None = None

    def feed_interest(self) -> tuple[list[Alta], list[int]]:
        if self._feed_all and not self.feed_altas:
            at = datetime.now(UTC)
            if self._feed_all_at is None:
                self._feed_all_at = at + FEED_ALL_AFTER
            if at < self._feed_all_at:
                return super().feed_interest()
            members = [e for e in self.universe if e.in_universe]
            self.feed_altas = [Alta(i, e.market, e.symbol, at) for i, e in enumerate(members, 1)]
        return super().feed_interest()

    def _append(self, name: str, rows: Iterable[Any]) -> None:
        with (self.folder / f"{name}.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
            for row in rows:
                fh.write(json.dumps(_plain(row), default=str, separators=(",", ":")) + "\n")

    def write_feed(self, lote: Lote) -> bool:
        for name in ("operaciones", "marks", "libros", "pruebas", "desconexiones", "cobertura"):
            rows = getattr(lote, name)
            self._append(f"feed_{name}", rows)
            self.counts[f"feed_{name}"] += len(rows)
        # Only its head, its answers and its disconnections stay in memory: the rows are in
        # the files, and a run of hours would keep them all (the measure of 02 §7.3.8 is the
        # recorder's, not this sink's).
        super().write_feed(replace(lote, operaciones=(), marks=(), libros=(), pruebas=()))
        self.counts["feed_lotes"] += 1
        return True

    def write_universe(self, entries: list[UniverseEntry]) -> None:
        super().write_universe(entries)
        self._append("universe", entries)

    def write_instruments(self, rows: list[InstrumentRow], observed_at: datetime) -> int:
        self._append("instruments", [{**_plain(r), "raw": None} for r in rows])
        return super().write_instruments(rows, observed_at)

    def write_funding(self, rows: list[FundingRow]) -> None:
        super().write_funding(rows)
        self._append("funding", rows)

    def write_tick(self, output: TickOutput) -> list[KeptEvidence]:
        """Appends the tick to its files. It keeps nothing for later decisions, so the
        late evidence is only written down: decisions on a PC run never use it."""
        self._append("flows", output.flows)
        self._append("ws_candles", output.ws_candles)
        self._append("own_candles", output.own_candles)
        self._append("gaps", output.gaps)
        self._append(
            "depth_slots",
            (
                {
                    "market": s.market,
                    "symbol": s.symbol,
                    "depth": s.depth,
                    "slot_start": s.slot_start,
                    "state": s.state.value,
                    "sequence": s.sequence,
                    "age_ms": s.age_ms,
                    "mid": s.metrics.mid if s.metrics else None,
                    "spread": s.metrics.spread if s.metrics else None,
                }
                for s in output.slots
            ),
        )
        self._append("late_books", output.late_books)
        self._append("late_minutes", output.late_minutes)  # before the database's filter
        self.counts.update("late_book" for _ in output.late_books)
        self.counts.update(f"late:{type(m).__name__}" for m in output.late_minutes)
        self.counts.update(f"slot:{s.state.value}" for s in output.slots)
        self.counts.update(f"flow:{f.channel}:{f.flow_state.value}" for f in output.flows)
        self.counts.update(f"own:{c.series}" for c in output.own_candles)
        self.counts.update("gap" for _ in output.gaps)
        self.counts.update("minute_snapshot" for _ in output.minute_snapshots)
        self.counts.update("index_rebuild_needed" for _ in output.index_rebuilds)
        return []

    def write_last_candles(self, decisions: list[CandleDecision]) -> None:
        self._append(
            "last_candles",
            (
                {
                    "market": d.market,
                    "symbol": d.symbol,
                    "minute": d.minute,
                    "state": d.state.value,
                    "flow": d.flow_state.value,
                    "differences": d.differences,
                    "rest_volume": d.rest.volume if d.rest else None,
                    "ws_volume": d.ws.volume if d.ws else None,
                }
                for d in decisions
            ),
        )
        self.counts.update(f"last:{d.state.value}" for d in decisions)

    def write_index_candles(self, candles: list[OwnCandle]) -> None:
        self._append("index_candles", candles)
        self.counts.update("index_rebuilt" for _ in candles)

    def write_exhausted_index(self, minutes: list[tuple[IndexMinute, int]]) -> None:
        self._append(
            "index_exhausted",
            (
                {
                    "symbol": m.symbol,
                    "minute": m.minute,
                    "flow_state": m.flow_state.value,
                    "attempts": attempts,
                }
                for m, attempts in minutes
            ),
        )
        self.counts.update("index_exhausted" for _ in minutes)


_DAY = timedelta(days=1)
_MINUTE = timedelta(minutes=1)


def _plain(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    return value
