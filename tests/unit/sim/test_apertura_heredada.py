"""The candles that open at the close of the one before (KS3, 02 §7.12.5): their extremes may be a
price that no trade of the minute had, and a target does not execute with it."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kbot.sim.alternativas import mundos
from kbot.sim.ordenes import (
    VelaLast,
    cruce_objetivo_velas,
    disparo_stop_velas,
    vela_atraviesa,
)
from tests.unit.sim.azar import con_salida
from tests.unit.sim.reglas import admite
from tests.unit.sim.test_alternativas import discrepant
from tests.unit.sim.test_huecos import gapped
from tests.unit.sim.test_motor import TIEMPOS, Q, at, op, plan, position, received, run, vela
from tests.unit.sim.test_resultado import minute, series

PRICES = st.integers(95, 105).map(D)


def kraken(before: D, trades: list[D]) -> VelaLast:
    """The candle of a minute as Kraken gives it: it opens at the last close."""
    prices = [before, *trades]
    return VelaLast(at(0), max(prices), min(prices), at(60), at(60), before)


@given(PRICES, st.lists(PRICES, max_size=4), PRICES, st.sampled_from([1, -1]))
def test_a_candle_never_makes_up_a_trade_past_the_target(before, trades, target, d) -> None:
    """Against the trades themselves: what it proves is true, and what it does not prove is only
    what cannot be told apart, with the open past the target and no trade further than it."""
    proved = vela_atraviesa(d, target, kraken(before, trades))
    true = any((price - target) * d > 0 for price in trades)
    assert not proved or true, "KS3 | a trade that no one made executes the target"
    if any((price - target) * d > 0 and (price - before) * d > 0 for price in trades):
        assert proved, "KS3 | a candle that proves the crossing is not taken"


@given(PRICES, st.lists(PRICES, min_size=1, max_size=4), PRICES, st.sampled_from([1, -1]))
def test_where_the_open_is_a_trade_the_extreme_is_enough(before, trades, target, d) -> None:
    own = replace(kraken(trades[0], trades), apertura=None)
    assert vela_atraviesa(d, target, own) == any((p - target) * d > 0 for p in trades), (
        "KS3 | KuCoin's candles prove what they proved"
    )


# The two traces of the review of F5-K2 (F5K2-03): open, high, low, close = 120, 120, 100, 100.
@pytest.mark.parametrize(
    ("d", "stop", "target", "candle"),
    [
        (1, "90", "110", kraken(D(120), [D(100)])),
        (-1, "130", "110", kraken(D(100), [D(120)])),
    ],
    ids=["largo", "corto"],
)
def test_the_close_of_the_minute_before_is_not_a_trade(d, stop, target, candle) -> None:
    assert cruce_objetivo_velas([candle], at(0), d, D(target)) is None, "KS3 | nobody traded there"
    own = replace(candle, apertura=None)
    assert cruce_objetivo_velas([own], at(0), d, D(target)) is own, "KS3 | in KuCoin, someone did"


def test_a_trade_further_than_an_open_past_the_target_counts() -> None:
    for d, before, trade in ((1, D(115), D(120)), (-1, D(105), D(100))):
        candle = kraken(before, [trade])
        found = cruce_objetivo_velas([candle], at(0), d, D(110))
        assert found is candle, f"KS3 | somebody traded past the target, {d}"


@pytest.mark.parametrize(("d", "stop"), [(1, "100"), (-1, "120")], ids=["largo", "corto"])
def test_a_stop_triggers_with_the_open_too(d, stop) -> None:
    """The last known price is already on the other side of it: in Kraken it triggers too."""
    price = D(stop)
    candle = kraken(price, [])
    found = disparo_stop_velas([candle], at(0), d, price)
    assert found is not None and found.vela is candle, "KS3 | the stop does not change"


@pytest.mark.parametrize(("opens", "sells"), [("111", False), ("110", True), ("100", True)])
def test_the_engine_in_a_gap(opens, sells) -> None:
    candle = replace(vela(2, "111", "99", 195), apertura=D(opens))
    sim = run(position(), plan(), gapped([], [candle], d=100, r=150), until=300)
    assert sells == any(s.suceso.startswith("objetivo:vela:") for s in sim.asentados), (
        "KS3 | the target waits for a trade past it"
    )


def renewed(velas):
    """A gap over minutes 1 and 2, and a last book after every exit: all the worlds end the same."""
    m = gapped([op(1, 3, "100")], velas, d=100, r=150)
    return replace(m, libros=(*m.libros, received("C9", 280)))


@pytest.mark.parametrize(("opens", "sells"), [("111", False), ("109", True)])
def test_a_version_of_a_discrepant_minute_keeps_its_open(opens, sells) -> None:
    """Minute 2, in a gap, with two highs: 105 and 111. That of 111 sells at 110 only if the
    minute did not open there."""
    candle = replace(vela(2, "105", "99", 195), apertura=D(opens))
    m = renewed([vela(1, "100", "99", 135), candle])
    s = series({minute(2): discrepant(("99", "99"), ("105", "111"))})
    closing = con_salida(plan(), at(200))  # so that every world ends closed
    with admite("KS3"):
        found = mundos(position(), closing, m, TIEMPOS, Q, at(300), 24, s)
    sold = [
        w
        for w in found.mundos
        if any(x.suceso.startswith("objetivo:vela:") for x in w.linea.asentados)
    ]
    assert bool(sold) == sells, "KS3 | the version does not make up the trade either"
    for w in found.mundos:
        for v in w.versiones:
            assert v.cruza == sells, "KS3 | a version that crosses nothing does not say so"
            assert all(x.apertura == D(opens) for x in v.supuestos), "KS3 | it keeps its open"


def test_a_supposed_candle_is_the_trade_itself() -> None:
    """Without its candle nothing says where it opened: what is supposed is that someone traded."""
    m = renewed([vela(1, "100", "99", 135)])
    s = series({minute(2): discrepant(("99", "99"), ("105", "111"))})
    closing = con_salida(plan(), at(200))  # so that every world ends closed
    with admite("KS3"):
        found = mundos(position(), closing, m, TIEMPOS, Q, at(300), 24, s)
    supposed = [x for w in found.mundos for v in w.versiones for x in v.supuestos]
    assert supposed and all(x.apertura is None for x in supposed), "KS3 | no open is made up"
