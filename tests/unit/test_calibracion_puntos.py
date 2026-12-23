"""What each minute gives to g and g(tau) (02 §6.11.13, F4E4-21): the candles, the minutes
without trades that somebody accredits, and the ones of which two candles disagree. The exact
value against a direct computation, and against every path of the last price that the minutes
allow, which is written in another way."""

from __future__ import annotations

import itertools
import random
from collections.abc import Sequence
from fractions import Fraction

import pytest

from tools.calibracion.medidas import (
    REGLAS,
    Dato,
    Discrepante,
    Punto,
    Silencio,
    Vela,
    Ventanas,
    puntos,
    range_samples,
)

F = Fraction
SILENT = Silencio("B")


def flat(price: int) -> Vela:
    return Vela(F(price), F(price), F(price))


def ranges(datos: Sequence[Dato], k: int) -> Ventanas:
    return range_samples(puntos(datos), [False] * len(datos), k)


def test_a_gap_cuts_the_anchor() -> None:
    # F4E4-21: nobody knows at what price the minutes after a gap stayed silent
    datos = [flat(100), None, SILENT, SILENT, SILENT, flat(100), flat(100), SILENT]
    given = puntos(datos)
    assert [p is not None for p in given] == [True, *[False] * 4, True, True, True]
    assert ranges(datos, 1).muestras == [0, 0]  # from the candle after the gap on
    assert ranges(datos, 2).muestras == [0]
    assert ranges(datos, 3).muestras == []
    # without the gap, every window of every horizon has its sample
    whole = [flat(100), SILENT, *datos[2:]]
    for k in (1, 2, 3, 5):
        assert ranges(whole, k).muestras == [0] * (len(whole) - k)


def test_the_two_closes_of_a_disagreement_live_on_while_nothing_is_traded() -> None:
    # F4E4-21: 100 or 110, several minutes without trades, and a flat candle at 100
    both = Discrepante((flat(100), flat(110)))
    datos = [flat(100), both, SILENT, SILENT, SILENT, flat(100)]
    assert puntos(datos)[1:5] == [
        Punto(F(110), F(100), (F(100), F(110)), rule) for rule in ("C", "B", "B", "B")
    ]
    for k in (1, 2, 3, 4, 5):
        assert ranges(datos, k).muestras == [F(1, 10)] * (len(datos) - k)
    # a candle has one close: the doubt ends there
    assert ranges([*datos, flat(100)], 1).muestras[-1] == 0


def test_a_disagreement_gives_the_envelope_of_every_candle() -> None:
    three = Discrepante(
        (Vela(F(105), F(99), F(101)), Vela(F(104), F(98), F(100)), Vela(F(106), F(100), F(101)))
    )
    assert puntos([three]) == [Punto(F(106), F(98), (F(100), F(101)), "C")]
    # it needs no minute before it, and the largest of its closes counts in the next
    assert ranges([three, flat(101)], 1).muestras == [F(1, 100)]
    assert ranges([three, flat(100)], 1).muestras == [F(1, 100)]
    assert ranges([three, flat(103)], 1).muestras == [F(3, 100)]
    with pytest.raises(ValueError, match="two candles"):
        Discrepante((flat(100),))


def test_a_silent_minute_needs_a_minute_before_it() -> None:
    assert puntos([SILENT, Silencio("A")]) == [None, None]
    assert puntos([flat(7), Silencio("A")]) == [flat(7), Punto(F(7), F(7), (F(7),), "A")]


def test_the_windows_of_each_rule_are_told_apart() -> None:
    datos = [
        flat(100),
        flat(101),
        Silencio("A"),
        flat(102),
        Discrepante((flat(102), flat(103))),
        SILENT,
        flat(103),
        flat(104),
    ]
    found = ranges(datos, 1)
    # (0,1) and (6,7) without any rule; A in (1,2), (2,3); C in (3,4), (4,5); B in (4,5), (5,6)
    assert found.con == {"A": 2, "B": 2, "C": 2}
    assert found.limpias == [F(1, 100), F(1, 103)]
    assert found.muestras[0] == found.limpias[0] and found.muestras[-1] == found.limpias[-1]
    assert len(found.muestras) == 7


def random_minutes(rng: random.Random, n: int, unknown: float = 0.08) -> list[Dato]:
    def candle() -> Vela:
        low = F(rng.randrange(90, 110), rng.choice((1, 1, 3, 7)))
        high = low + F(rng.randrange(0, 6), rng.choice((1, 2, 3)))
        return Vela(high, low, low + (high - low) * F(rng.randrange(0, 5), 4))

    out: list[Dato] = []
    for _ in range(n):
        kind = rng.random()
        if kind < unknown:
            out.append(None)
        elif kind < 0.45:
            out.append(Silencio(rng.choice(("A", "B"))))
        elif kind < 0.65:
            out.append(Discrepante(tuple(candle() for _ in range(rng.choice((2, 2, 3))))))
        else:
            out.append(candle())
    return out


def direct(datos: Sequence[Dato], excluded: Sequence[bool], k: int) -> Ventanas:
    """The table of §6.11.13 written again, window by window."""
    minutes: list[tuple[Fraction, Fraction, set[Fraction], str | None] | None] = []
    for dato in datos:
        before = minutes[-1][2] if minutes and minutes[-1] is not None else set()
        if isinstance(dato, Vela):
            minutes.append((dato.high, dato.low, {dato.close}, None))
        elif isinstance(dato, Discrepante):
            highs, lows, closes = zip(*((v.high, v.low, v.close) for v in dato.velas), strict=True)
            minutes.append((max(highs), min(lows), set(closes), "C"))
        elif isinstance(dato, Silencio) and before:
            minutes.append((max(before), min(before), before, dato.regla))
        else:
            minutes.append(None)
    out = Ventanas([], [], dict.fromkeys(REGLAS, 0))
    for t in range(1, len(minutes) - k + 1):
        window = minutes[t - 1 : t + k]
        if any(m is None for m in window) or any(excluded[t - 1 : t + k]):
            continue
        given = [m for m in window if m is not None]
        high, low = max(m[0] for m in given[1:]), min(m[1] for m in given[1:])
        sample = max((max(high, c) - min(low, c)) / min(low, c) for c in given[0][2])
        rules = {m[3] for m in given} - {None}
        out.muestras.append(sample)
        if not rules:
            out.limpias.append(sample)
        for rule in rules:
            out.con[str(rule)] += 1
    return out


@pytest.mark.parametrize("seed", range(40))
def test_the_samples_are_those_of_the_table(seed: int) -> None:
    rng = random.Random(seed)
    datos = random_minutes(rng, rng.randrange(1, 150))
    excluded = [rng.random() < 0.03 for _ in datos]
    for k in (1, 2, 5, 15):
        got = range_samples(puntos(datos), excluded, k)
        assert got == direct(datos, excluded, k), k


# the paths of the last price ----------------------------------------------------------------

NOWHERE = (F(1, 10**6), F(10**6))  # a price that no candle has: what a minute nobody knows had
Minute = tuple[Fraction, Fraction, Fraction]  # high, low and close


def paths(datos: Sequence[Dato]) -> list[list[Minute]]:
    """Every path of the last price that the minutes allow: a candle is the one, or one of
    those that disagree; without trades the price stays; and where nobody knows, it may have
    been anywhere, also before the first minute."""
    found: list[list[Minute]] = [[(p, p, p)] for p in NOWHERE]
    for dato in datos:
        options: list[Minute] = []
        if isinstance(dato, Vela | Discrepante):
            candles = (dato,) if isinstance(dato, Vela) else dato.velas
            options = [(v.high, v.low, v.close) for v in candles]
        elif dato is None:
            options = [(p, p, p) for p in NOWHERE]
        found = [[*path, option] for path in found for option in options or [(path[-1][2],) * 3]]
    return [path[1:] for path in found]


def windows(datos: Sequence[Dato], k: int) -> dict[int, Fraction]:
    """The sample of each window by its first minute, found one window at a time."""
    given = puntos(datos)
    out = {}
    for t in range(1, len(datos) - k + 1):
        one = range_samples(given[t - 1 : t + k], [False] * (k + 1), k).muestras
        if one:
            (out[t],) = one
    return out


@pytest.mark.parametrize("seed", range(60))
def test_no_sample_is_less_than_the_range_of_a_path(seed: int) -> None:
    rng = random.Random(1000 + seed)
    datos = random_minutes(rng, rng.randrange(2, 9), unknown=0.15)
    every = paths(datos)
    for k in (1, 2, 3, 5):
        got = windows(datos, k)
        for t in range(1, len(datos) - k + 1):
            spans = [path[t - 1 : t + k] for path in every]
            unknown = any(price in NOWHERE for span in spans for minute in span for price in minute)
            assert (t in got) is not unknown, (seed, k, t)  # a sample only of what is known
            if unknown:
                continue
            widest = max(
                (max(close, *(m[0] for m in rest)) - bottom) / bottom
                for (_, _, close), *rest in spans
                for bottom in (min(close, *(m[1] for m in rest)),)
            )
            assert got[t] >= widest, (seed, k, t)
        assert list(got.values()) == ranges(datos, k).muestras


def test_the_paths_reach_every_kind_of_minute() -> None:
    # what the test above rests on: each pair of kinds, one after the other, many times
    seen: dict[tuple[str, str], int] = {}
    for seed in range(60):
        rng = random.Random(1000 + seed)
        datos = random_minutes(rng, rng.randrange(2, 9), unknown=0.15)
        for pair in itertools.pairwise(type(d).__name__ for d in datos):
            seen[pair] = seen.get(pair, 0) + 1
    assert len(seen) == 16 and min(seen.values()) >= 3, seen
