"""The quality rules that depend on the exchange (02 §7.10.8, F5K1-03). The core, the feed and the
contrast take them at their start; without saying anything, they are KuCoin's."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Reglas:
    exchange: str  # as in ``market.exchange``
    mercados: tuple[str, ...]  # one connection for each
    # The own candle against that of REST: prices and volume equal, or prices within a tick.
    vela_exacta: bool
    # How many times a candle counts each trade. KuCoin's of UTA, twice [H, 25 Dec 2026: 4,009
    # minutes with trades of Spot and Futures, all exactly double; the Classic candles and the
    # 24 h figures count it once].
    lados: int
    abre_en_el_cierre: bool  # whether a candle opens at the close of the one before
    # Whether the mark-price channel brings the 60 values of a minute, with their index. If not,
    # it never is S1, and both candles come from the history.
    mark_del_canal: bool
    # Whether a mark comes with its time in ns too (KR12), for ``feed_marks.hora_ns``.
    mark_con_ns: bool
    # Whether every level of the 50-level book is good to execute. Kraken's checksum vouches for 10
    # of them, so its feed has only the book of 5 (KS4, §7.12.5); the recorder keeps both.
    libro_50: bool


KUCOIN = Reglas(
    exchange="kucoin",
    mercados=("SPOT", "FUTURES"),
    vela_exacta=False,
    lados=2,
    abre_en_el_cierre=False,
    mark_del_canal=True,
    mark_con_ns=False,
    libro_50=True,
)
KRAKEN = Reglas(
    exchange="kraken",
    mercados=("FUTURES",),
    vela_exacta=True,
    lados=1,
    abre_en_el_cierre=True,
    mark_del_canal=False,
    mark_con_ns=True,
    libro_50=False,
)
