"""The check of a covered minute of the feed against its REST candle (02 §7.3.13, F5E3C2-02).

A pure library: what decides whether a minute is checked, with which cut of the batches,
and what the check says. ``alimento_db`` reads its inputs and writes its row to
``market.feed_rest_checks``, whose trigger reads the candle and the cut again.

- **The cut** of a minute ``m`` has two anchors: ``corte_vela``, the lowest batch whose mark
  is not before the ``recorded_at`` of the REST candle of ``m``; and ``corte_cobertura``, the
  lowest batch with an abierta of the instrument from ``m`` or before that no cerrada ends
  before ``m`` + 60 s. The cut is the higher one, and only the rows of the batches up to it
  count: they never change once written, so a restart finds the same cut and the same row.
- **The minutes left out** are those §7.3.6 resolves as a gap with their candle (S29): from
  the minute of ``a - L`` to that of ``r`` of each disconnection of the market, and of each
  interval lost by the chain, of the batches up to the cut.
- **The trades** of the minute are those of the batches up to the cut with their ``M`` in it,
  received from ``m`` - ``VENTANA``: a trade received before that would need KuCoin's clock
  five minutes ahead of the server's, and with that bound the base reads them by batch, a few
  minutes of rows, and not every row of the instrument.
- **The check** compares those trades with the candle, exactly:
  ``rest_sin_feed`` (the candle has volume and the feed no trade), ``feed_sin_rest`` (the
  reverse), ``apertura``, ``maximo``, ``minimo`` and ``cierre`` (by ``M`` and sequence, as
  numbers) and ``volumen`` (the candle's volume is not the sum of the sizes). With none it is
  ``compatible``; otherwise ``discrepa``, with all its reasons. It says how the aggregates
  differ, not why: a discrepancy is no proven loss, and equal extremes do not rule out
  another first crossing (F5E3C2-12). F5-E5 resolves it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from kbot.ingest.alimento import Operacion
from kbot.market.timeutil import floor_to

MINUTO = timedelta(minutes=1)
L = timedelta(seconds=2)  # D26: the delay of §7.3.6, the same as S29's
VENTANA = timedelta(minutes=5)  # a trade of a minute counts if received from it minus this
MOTIVOS = ("rest_sin_feed", "feed_sin_rest", "apertura", "maximo", "minimo", "cierre", "volumen")
ESTADOS = ("cerrada_rest", "cerrada_cruzada", "discrepante")  # a REST candle of ``last``


@dataclass(frozen=True, slots=True)
class Vela:
    """The REST candle of ``last`` of a minute, as ``market.candles`` holds it."""

    market: str
    symbol: str
    minute: datetime
    recorded_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True, slots=True)
class LoteEscrito:
    batch_id: int
    hasta: datetime
    sha256: str
    lost: tuple[datetime, datetime] | None = None


@dataclass(frozen=True, slots=True)
class Cobertura:
    """An answer of the instrument's coverage and the batch that wrote it."""

    batch_id: int
    interest_id: int
    kind: str  # abierta, imposible or cerrada
    desde: datetime | None = None
    hasta: datetime | None = None


@dataclass(frozen=True, slots=True)
class Corte:
    corte_vela: int
    corte_cobertura: int
    sha256: str  # that of the batch of the cut

    @property
    def lote(self) -> int:
        return max(self.corte_vela, self.corte_cobertura)


@dataclass(frozen=True, slots=True)
class Resultado:
    operaciones: int
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal | None
    volume: Decimal
    motivos: tuple[str, ...]

    @property
    def resultado(self) -> str:
        return "discrepa" if self.motivos else "compatible"


@dataclass(frozen=True, slots=True)
class Comprobacion:
    """What a minute with its cut gives: its check, or None if it is left out (S29)."""

    vela: Vela
    corte: Corte
    resultado: Resultado | None


def comprobar(
    vela: Vela,
    lotes: Iterable[LoteEscrito],
    cobertura: Iterable[Cobertura],
    desconexiones: Iterable[tuple[datetime, datetime, int]],
    operaciones: Iterable[tuple[int, Operacion]],
) -> Comprobacion | None:
    """The check of the minute of ``vela``, or None while it has no cut (R11 to R13)."""
    lotes = list(lotes)
    cut = corte(vela, lotes, cobertura)
    if cut is None:
        return None
    if fuera(vela.minute, lotes, desconexiones, cut.lote):
        return Comprobacion(vela, cut, None)
    return Comprobacion(vela, cut, contraste(vela, operaciones, cut.lote))


def corte(vela: Vela, lotes: Iterable[LoteEscrito], cobertura: Iterable[Cobertura]) -> Corte | None:
    """The cut of the minute of ``vela``, or None while one of its anchors is missing."""
    by_id = {b.batch_id: b for b in lotes}
    after = [b.batch_id for b in by_id.values() if b.hasta >= vela.recorded_at]
    if not after:
        return None
    closes = {c.interest_id: c.hasta for c in cobertura if c.kind == "cerrada"}
    end = vela.minute + MINUTO
    covering = [
        c.batch_id
        for c in cobertura
        if c.kind == "abierta"
        and c.desde is not None
        and c.desde <= vela.minute
        and ((closed := closes.get(c.interest_id)) is None or closed >= end)
    ]
    if not covering:
        return None
    anchors = (min(after), min(covering))
    return Corte(*anchors, by_id[max(anchors)].sha256)


def fuera(
    minute: datetime,
    lotes: Iterable[LoteEscrito],
    desconexiones: Iterable[tuple[datetime, datetime, int]],
    hasta_lote: int,
) -> bool:
    """Whether §7.3.6 resolves ``minute`` as a gap (S29), by what the batches up to
    ``hasta_lote`` say: a disconnection ``(started_at, recibido, batch_id)`` of the market
    or an interval lost by the chain, from the minute of its start minus ``L`` to that of its
    end."""
    spans = [(a, r) for a, r, batch in desconexiones if batch <= hasta_lote]
    spans += [b.lost for b in lotes if b.lost is not None and b.batch_id <= hasta_lote]
    return any(floor_to(a - L, MINUTO) <= minute <= floor_to(r, MINUTO) for a, r in spans)


def contraste(
    vela: Vela, operaciones: Iterable[tuple[int, Operacion]], hasta_lote: int
) -> Resultado:
    """The check of the minute of ``vela`` with the trades ``(batch_id, trade)`` of its
    instrument, of the batches up to ``hasta_lote``, received from the minute minus
    ``VENTANA``, whose ``M`` is in it: by ``M`` and sequence as numbers. A sequence received
    twice (two connections of a rotation) is one trade, the first received."""
    start = _ns(vela.minute)
    end = _ns(vela.minute + MINUTO)
    since = vela.minute - VENTANA
    first: dict[int, Operacion] = {}  # a sequence received twice is one trade: the first
    for batch, o in operaciones:
        if (
            batch <= hasta_lote
            and (o.market, o.symbol) == (vela.market, vela.symbol)
            and o.recibido >= since
            and start <= int(o.kucoin_time) < end
        ):
            seen = first.get(int(o.sequence))
            if seen is None or (o.recibido, o.orden) < (seen.recibido, seen.orden):
                first[int(o.sequence)] = o
    keyed = sorted(((int(o.kucoin_time), seq), o) for seq, o in first.items())
    trades = [(Decimal(o.price), Decimal(o.size)) for _, o in keyed]
    volume = sum((size for _, size in trades), Decimal(0))
    reasons: list[str] = []
    if not trades:
        if vela.volume > 0:
            reasons.append("rest_sin_feed")
        return Resultado(0, None, None, None, None, volume, tuple(reasons))
    if vela.volume == 0:
        reasons.append("feed_sin_rest")
    prices = [price for price, _ in trades]
    found = (prices[0], max(prices), min(prices), prices[-1])
    for name, mine, theirs in zip(
        ("apertura", "maximo", "minimo", "cierre"),
        found,
        (vela.open, vela.high, vela.low, vela.close),
        strict=True,
    ):
        if mine != theirs:
            reasons.append(name)
    if volume != vela.volume:
        reasons.append("volumen")
    return Resultado(len(trades), *found, volume, tuple(reasons))


def _ns(moment: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=moment.tzinfo)
    delta = moment - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
