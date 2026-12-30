"""KS2 and KS8 (02 §7.12.4 and §7.12.5) against accounts made by hand, and against a second one that
looks at every millisecond. The figures of the traces are those of the approved design."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from fractions import Fraction as F
from itertools import pairwise
from math import ceil

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from kbot.kraken.cuentas import (
    HORA,
    MINUTO,
    Cambio,
    Cobro,
    CuentasError,
    Escalon,
    Estado,
    Juicio,
    Lectura,
    MarkVisto,
    MinutoCiego,
    SinMedir,
    Tasa,
    Vida,
    financiacion,
    liquidaciones,
)

MS = 10**6
T = 500_000 * HORA
ANCHO = Escalon(D(0), D(10**9), D("0.05"), D("0.5"))


def tasas(*absolute: str, price: str = "100", since: int = T) -> dict[int, Tasa]:
    """The rate of each hour from ``since``, relative to ``price``."""
    return {
        since + i * HORA: Tasa(since + i * HORA, D(a) / D(price), D(a))
        for i, a in enumerate(absolute)
    }


# --- KS2: the funding ---------------------------------------------------------------------------


def test_a_partial_close_after_a_minute_pays_what_the_design_says() -> None:
    """§7.12.4: 100 contracts at 100, 99 closed after a minute, 0.5 % an hour."""
    changes = [Cambio(T, 100), Cambio(T + MINUTO, 1), Cambio(T + HORA, 0)]
    paid = [Cobro(T, 100, D("0.005"), D(100), D(50))]
    (hour,) = financiacion(1, D(1), changes, paid, tasas("0.5")).horas
    assert (hour.asentado, hour.exacto) == (50, F(1325, 1000)), "KS2"
    assert (hour.cantidad, hour.precio, hour.redondeo) == (F(48675, 1000), 0, 0), "KS2"


def test_payments_that_cancel_do_not_cancel_their_differences() -> None:
    changes = [Cambio(T, 1), Cambio(T + HORA + HORA // 2, 0)]
    rates = tasas("1", "-2")
    paid = [
        Cobro(T, 1, D("0.01"), D(110), D("1.1")),
        Cobro(T + HORA, 1, D("-0.02"), D(100), D("-2")),
    ]
    found = financiacion(1, D(1), changes, paid, rates)
    assert [h.diferencia for h in found.horas] == [F(1, 10), -1], "KS2"
    assert (found.diferencia, found.absoluta) == (F(-9, 10), F(11, 10)), "KS2"
    assert [(h.cantidad, h.precio) for h in found.horas] == [(0, F(1, 10)), (-1, 0)], "KS2"


def test_an_hour_that_nobody_booked_is_all_a_difference() -> None:
    """Opened and closed within an hour: the model charges nothing."""
    changes = [Cambio(T + MINUTO, 4), Cambio(T + 31 * MINUTO, 0)]
    (hour,) = financiacion(-1, D("0.5"), changes, [], tasas("3")).horas
    assert (hour.asentado, hour.exacto, hour.cantidad) == (0, -3, 3), "KS2"


def test_the_rounding_of_the_ledger_goes_apart() -> None:
    changes = [Cambio(T, 3), Cambio(T + HORA, 0)]
    paid = [Cobro(T, 3, D("0.01"), D(100), D("3.01"))]
    (hour,) = financiacion(1, D(1), changes, paid, tasas("1")).horas
    assert (hour.cantidad, hour.precio, hour.redondeo) == (0, 0, F(1, 100)), "KS2"


def test_a_payment_at_the_very_end_is_only_of_the_model() -> None:
    changes = [Cambio(T, 1), Cambio(T + HORA, 0)]
    paid = [Cobro(T + i * HORA, 1, D("0.01"), D(100), D(1)) for i in range(2)]
    found = financiacion(1, D(1), changes, paid, tasas("1", "1"))
    assert [h.diferencia for h in found.horas] == [0, 1], "KS2"


@pytest.mark.parametrize("what", ["an hour without its rate", "another rate"])
def test_what_cannot_be_measured_is_said(what: str) -> None:
    changes = [Cambio(T, 1), Cambio(T + 2 * HORA, 0)]
    paid = [Cobro(T, 1, D("0.01"), D(100), D(1))]
    rates = tasas("1") if what == "an hour without its rate" else tasas("1.5", "1")
    with pytest.raises(SinMedir):
        financiacion(1, D(1), changes, paid, rates)
        raise AssertionError("KS2 | " + what)


@pytest.mark.parametrize(
    "changes",
    [
        [Cambio(T, 1)],
        [Cambio(T, 1), Cambio(T + 1, 2)],
        [Cambio(T, 1), Cambio(T - 1, 0)],
        [Cambio(T, 0), Cambio(T + 1, 0)],
    ],
)
def test_what_is_not_a_life_is_refused(changes: list[Cambio]) -> None:
    with pytest.raises(CuentasError):
        financiacion(1, D(1), changes, [], tasas("1"))


def test_a_payment_outside_the_life_is_refused() -> None:
    changes = [Cambio(T + 1, 1), Cambio(T + 2, 0)]
    paid = [Cobro(T + HORA, 1, D("0.01"), D(100), D(1))]
    with pytest.raises(CuentasError):
        financiacion(1, D(1), changes, paid, tasas("1", "1"))


cents = st.integers(-500, 500).map(lambda n: D(n) / 100)


@settings(max_examples=300, deadline=None)
@given(
    direction=st.sampled_from((1, -1)),
    size=st.sampled_from((D(1), D("0.0001"), D(1000))),
    start=st.integers(0, 90),
    closes=st.lists(st.tuples(st.integers(0, 100), st.integers(1, 9)), min_size=1, max_size=4),
    absolute=st.lists(cents, min_size=8, max_size=8),
    marks=st.lists(st.integers(50, 200), min_size=8, max_size=8),
    index=st.integers(50, 200),
    noise=cents,
)
def test_the_three_parts_are_the_difference_and_the_bound_holds(
    direction: int, size: D, start: int, closes: list[tuple[int, int]], absolute: list[D],
    marks: list[int], index: int, noise: D,
) -> None:  # fmt: skip
    """Any life, with the exact funding taken minute by minute by another account."""
    at, total = start, sum(n for _, n in closes)
    changes = [Cambio(T + at * MINUTO, total)]
    for wait, n in closes:
        at, total = at + wait, total - n
        changes.append(Cambio(T + at * MINUTO, total))
    rates = {
        T + i * HORA: Tasa(T + i * HORA, a / 128, a) for i, a in enumerate(absolute)
    }  # an index of 128: exact

    def held(minute: int) -> int:
        now = 0
        for change in changes:
            if change.instante <= T + minute * MINUTO:
                now = change.contratos
        return now

    paid = [
        Cobro(T + i * HORA, n, r.relativa, D(marks[i]),
              direction * size * n * r.relativa * marks[i] + noise)
        for i, r in enumerate(rates.values())
        if (n := held(60 * i)) and T + i * HORA < changes[-1].instante
    ]  # fmt: skip
    found = financiacion(direction, size, changes, paid, rates)
    x = F(size)
    exact = sum((direction * x * held(m) * F(absolute[m // 60]) / 60 for m in range(at)), F(0))
    assert sum((h.exacto for h in found.horas), F(0)) == exact, "KS2"
    booked = sum((F(p.pagado) for p in paid), F(0))
    assert found.diferencia == booked - exact, "KS2"
    by_hour = {p.hora: p for p in paid}
    for hour in found.horas:
        assert hour.cantidad + hour.precio + hour.redondeo == hour.diferencia, "KS2"
        i = (hour.hora - T) // HORA
        mean = F(sum(held(60 * i + m) for m in range(60) if 60 * i + m < at), 60)
        p = by_hour.get(hour.hora)
        n, mark = (p.contratos, p.mark) if p else (0, D(0))
        rate, over = abs(F(rates[hour.hora].relativa)), abs(F(absolute[i]))
        bound = over * abs(n - mean) + rate * n * abs(F(mark) - 128)
        assert abs(hour.diferencia - hour.redondeo) <= x * bound, "KS2"


# --- KS8: the liquidation -----------------------------------------------------------------------


def vida(
    direction: int,
    states: list[tuple[int, int, str, str]],
    marks: list[tuple[int, str]],
    rates: dict[int, Tasa],
    *,
    liquidada: int | None = None,
    ciegos: tuple[MinutoCiego, ...] = (),
    escalon: Escalon = ANCHO,
    r_mod: str = "0.051",
) -> Vida:
    return Vida(
        direction,
        D(1),
        tuple(Estado(at, n, D(notional), D(margin)) for at, n, notional, margin in states),
        tuple(MarkVisto(at, D(value)) for at, value in marks),
        ciegos,
        rates,
        escalon,
        D(r_mod),
        liquidada,
    )


S = 10**9
NADIE = dict.fromkeys(Lectura)


def test_a_life_without_scares_is_vouched_for() -> None:
    life = vida(
        1, [(T + S, 1, "100", "100"), (T + 9 * S, 0, "0", "0")], [(T, "100"), (T + 5 * S, "90")],
        tasas("0.01"),
    )  # fmt: skip
    found = liquidaciones(life)
    assert (found.juicio, found.instantes) == (Juicio.ACREDITADA, NADIE), "KS8"


def test_to_touch_the_maintenance_is_enough() -> None:
    """With the maintenance over the entry it is 5, and the mark is worth exactly 5 for a while."""
    life = vida(
        1, [(T, 1, "100", "100"), (T + 9 * S, 0, "0", "0")],
        [(T, "100"), (T + 2 * S, "5"), (T + 4 * S, "100")], tasas("0"),
    )  # fmt: skip
    found = liquidaciones(life)
    assert found.juicio is Juicio.DISCUTIBLE, "KS8"
    entry = {Lectura.ENTRADA_MARGEN: T + 2 * S, Lectura.ENTRADA_MONEDERO: T + 2 * S}
    assert found.instantes == {**NADIE, **entry}, "KS8"


def test_the_short_of_the_design_is_arguable() -> None:
    """§7.12.5: it receives 0.5 % at T and the mark is at 190.6 a second later. The model has the
    0.5 already; with the maintenance over the mark, Kraken liquidates it."""
    life = vida(
        -1,
        [(T, 1, "100", "100"), (T, 1, "100", "100.5"), (T + 3 * S, 0, "0", "0")],
        [(T - S, "100"), (T + S, "190.6"), (T + 2 * S, "100")],
        tasas("-0.5"),
    )
    found = liquidaciones(life)
    assert found.juicio is Juicio.DISCUTIBLE, "KS8"
    assert found.instantes == {
        Lectura.ENTRADA_MARGEN: None,
        Lectura.ENTRADA_MONEDERO: None,
        Lectura.MARK_MARGEN: T + S,
        Lectura.MARK_MONEDERO: T + S,
    }, "KS8"


def _largo_que_paga(cierre: int, reduce: int | None = None) -> Vida:
    """F5K2-05: a long at 100 whose mark falls to 10 in the first instant and is not seen again. Its
    maintenance is 5 over the entry; it pays 5 in 820 ms, between two marks."""
    rate = str(D(5) * 3_600_000 / 820)
    absolute = D(5) * D(3_600_000) / D(820)
    rates = {T: Tasa(T, D(rate) / 100, absolute)}
    states = [(T, 1, "100", "100")]
    if reduce is not None:
        states = [(T, 2, "200", "200"), (T + reduce * MS, 1, "100", "100")]
    return vida(1, [*states, (T + cierre * MS, 0, "0", "0")], [(T, "10")], rates)


@pytest.mark.parametrize(("close", "there"), [(819, False), (820, True), (821, True), (1100, True)])
def test_a_crossing_between_two_marks_is_found_where_it_is(close: int, there: bool) -> None:
    found = liquidaciones(_largo_que_paga(close))
    at = found.instantes[Lectura.ENTRADA_MARGEN]
    assert found.instantes[Lectura.ENTRADA_MONEDERO] is None, "KS8"
    if not there:
        assert at is None, "KS8"
        return
    # the rate is a decimal, so the instant is a fraction next to the 820 ms, never rounded
    assert at is not None and abs(at - (T + 820 * MS)) < 1, "KS8"
    assert found.juicio is Juicio.DISCUTIBLE, "KS8"


def test_a_reduction_after_the_crossing_does_not_hide_it() -> None:
    at = liquidaciones(_largo_que_paga(1100, reduce=900)).instantes[Lectura.ENTRADA_MARGEN]
    assert at is not None and abs(at - (T + 820 * MS)) < 1, "KS8"


def test_what_a_reduction_takes_away_takes_its_funding() -> None:
    """Half of it is closed at 400 ms, with half of what it owed: it crosses where it did."""
    at = liquidaciones(_largo_que_paga(1100, reduce=400)).instantes[Lectura.ENTRADA_MARGEN]
    assert at is not None and abs(at - (T + 820 * MS)) < 1, "KS8"


def test_the_crossing_on_each_side_of_a_change_of_hour() -> None:
    """The rate is ten times larger from the hour on: 1 of the 5 is paid before."""
    before, slow = T + HORA - 1000 * MS, D(3_600)  # 0.001 a ms
    for rate, lands in (("0", None), ("36000", T + HORA + 400 * MS)):
        rates = {T: Tasa(T, slow / 100, slow), T + HORA: Tasa(T + HORA, D(rate) / 100, D(rate))}
        life = vida(1, [(before, 1, "100", "100"), (T + HORA + S, 0, "0", "0")],
                    [(before, "10")], rates)  # fmt: skip
        assert liquidaciones(life).instantes[Lectura.ENTRADA_MARGEN] == lands, "KS8"


def test_the_model_and_the_readings_may_agree() -> None:
    """The mark jumps past the price of all of them at once."""
    end = T + 5 * S
    life = vida(-1, [(T, 1, "100", "100"), (end, 0, "0", "0")], [(T, "100"), (end, "200")],
                tasas("0.01"), liquidada=end)  # fmt: skip
    found = liquidaciones(life)
    assert (found.juicio, set(found.instantes.values())) == (Juicio.ACREDITADA, {F(end)}), "KS8"


def test_a_liquidation_that_only_the_model_sees_is_arguable() -> None:
    """The mark at 5.2 is between the two maintenances: only the model has the 0.1 % of the fee."""
    end = T + 5 * S
    life = vida(1, [(T, 1, "100", "100"), (end, 0, "0", "0")], [(T, "100"), (end, "5.2")],
                tasas("0"), liquidada=end, r_mod="1")  # fmt: skip
    found = liquidaciones(life)
    assert (found.juicio, found.instantes) == (Juicio.DISCUTIBLE, NADIE), "KS8"


def test_what_liquidates_at_the_instant_of_the_close_counts() -> None:
    end = T + 5 * S
    life = vida(-1, [(T, 1, "100", "100"), (end, 0, "0", "0")], [(T, "100"), (end, "200")],
                tasas("0.01"))  # fmt: skip
    found = liquidaciones(life)
    assert (found.juicio, set(found.instantes.values())) == (Juicio.DISCUTIBLE, {F(end)}), "KS8"


M0 = T + MINUTO


@pytest.mark.parametrize(
    ("candle", "judged"),
    [
        ((D(60), D(130)), Juicio.ACREDITADA),
        ((D("6.2"), D(130)), Juicio.ACREDITADA),
        ((D(6), D(130)), Juicio.SIN_MEDIR),  # it owes up to 1 of the 5 that are left
        (None, Juicio.SIN_MEDIR),
    ],
)
def test_a_blind_minute_is_looked_at_with_its_candle(
    candle: tuple[D, D] | None, judged: Juicio
) -> None:
    rates = {T: Tasa(T, D("0.3"), D(30))}  # half a dollar a minute
    life = vida(
        1, [(T, 1, "100", "100"), (M0 + MINUTO, 0, "0", "0")], [(T, "100"), (M0 + MINUTO, "100")],
        rates, ciegos=(MinutoCiego(M0, candle),),
    )  # fmt: skip
    assert liquidaciones(life).juicio is judged, "KS8"


def test_after_a_blind_minute_the_mark_is_not_known_until_the_next_one() -> None:
    """The candle bounds the last price of its minute, and it owes more as the time goes."""
    rates = {T: Tasa(T, D("0.3"), D(30))}
    states = [(T, 1, "100", "100"), (M0 + 10 * MINUTO, 0, "0", "0")]
    blind = (MinutoCiego(M0, (D("6.2"), D(130))),)
    for seen, judged in ((M0 + MINUTO, Juicio.ACREDITADA), (M0 + 5 * MINUTO, Juicio.SIN_MEDIR)):
        life = vida(1, states, [(T, "100"), (seen, "100")], rates, ciegos=blind)
        assert liquidaciones(life).juicio is judged, "KS8"


def test_the_model_is_looked_at_in_a_blind_minute_too() -> None:
    """The funding it has booked is not that of any reading."""
    states = [(T, 1, "100", "100"), (T, 1, "100", "60"), (M0 + MINUTO, 0, "0", "0")]
    life = vida(1, states, [(T, "100"), (M0 + MINUTO, "100")], tasas("0"),
                ciegos=(MinutoCiego(M0, (D(40), D(100))),))  # fmt: skip
    assert liquidaciones(life).juicio is Juicio.SIN_MEDIR, "KS8"


def test_an_entry_after_a_blind_minute_does_not_know_its_mark() -> None:
    states = [(M0 + MINUTO + S, 1, "100", "100"), (M0 + MINUTO + 9 * S, 0, "0", "0")]
    for low, judged in ((D(50), Juicio.ACREDITADA), (D(4), Juicio.SIN_MEDIR)):
        life = vida(1, states, [(T, "100")], tasas("0"), ciegos=(MinutoCiego(M0, (low, D(130))),))
        assert liquidaciones(life).juicio is judged, "KS8"
    found = liquidaciones(replace(life, ciegos=(), marks=()))
    assert (found.juicio, found.motivo) == (Juicio.SIN_MEDIR, "no hay mark al abrir"), "KS8"


def test_what_was_arguable_before_a_blind_minute_still_is() -> None:
    states = [(T, 1, "100", "100"), (M0 + MINUTO, 0, "0", "0")]
    life = vida(1, states, [(T, "100"), (T + S, "1"), (T + 2 * S, "100")], tasas("0"),
                ciegos=(MinutoCiego(M0, (D(1), D(100))),))  # fmt: skip
    assert liquidaciones(life).juicio is Juicio.DISCUTIBLE, "KS8"


def test_a_value_outside_its_bracket_counts_only_if_no_maintenance_liquidates_it() -> None:
    states = [(T, 1, "100", "100"), (T + 9 * S, 0, "0", "0")]
    tier = Escalon(D(0), D(105), D("0.05"), D("0.5"))
    for mark, judged in (("110", Juicio.ACREDITADA), ("40", Juicio.ACREDITADA)):
        life = vida(1, states, [(T, "100"), (T + S, mark)], tasas("0"), escalon=tier)
        assert liquidaciones(life).juicio is judged, "KS8"
    # it went out of it, and then a half would have liquidated it
    marks = [(T, "100"), (T + S, "110"), (T + 2 * S, "40")]
    found = liquidaciones(vida(1, states, marks, tasas("0"), escalon=tier))
    assert (found.juicio, found.instantes) == (Juicio.SIN_MEDIR, NADIE), "KS8"


def test_without_the_rate_of_an_hour_it_is_not_measured() -> None:
    states = [(T, 1, "100", "100"), (T + HORA + S, 0, "0", "0")]
    found = liquidaciones(vida(1, states, [(T, "100")], tasas("1")))
    assert (found.juicio, found.motivo) == (
        Juicio.SIN_MEDIR, "falta la tasa absoluta de una hora"), "KS8"  # fmt: skip


@example(direction=-1, first=1, steps=[(38, 0)], marks=[(38, 1)], pace=[0, -28], offset=4)
@settings(max_examples=400, deadline=None)
@given(
    direction=st.sampled_from((1, -1)),
    first=st.integers(1, 6),
    steps=st.lists(st.tuples(st.integers(0, 40), st.integers(0, 2)), min_size=1, max_size=4),
    marks=st.lists(st.tuples(st.integers(1, 40), st.integers(1, 210)), max_size=5),
    pace=st.lists(st.integers(-30, 30), min_size=2, max_size=2),
    offset=st.integers(0, 60),
)
def test_each_instant_is_that_of_an_account_kept_every_millisecond(
    direction: int, first: int, steps: list[tuple[int, int]], marks: list[tuple[int, int]],
    pace: list[int], offset: int,
) -> None:  # fmt: skip
    """The second account knows nothing of lines: it adds what each ms pays and looks. ``pace`` is
    paid by a coin in each ms, in tenths; the hour changes ``offset`` ms after the entry. In the
    example the line crosses within a ms, and at the end of it a mark would save the position."""
    entry = T + HORA - offset * MS
    rates = {
        T + i * HORA: Tasa(T + i * HORA, D(p) * 3600, D(p) * 360_000) for i, p in enumerate(pace)
    }
    held, changes = [first], [0]
    for wait, n in steps:
        if held[-1] - n > 0 and n:
            held.append(held[-1] - n)
            changes.append(changes[-1] + wait)
    held.append(0)
    changes.append(changes[-1] + steps[-1][0])
    end, seen, at = changes[-1], [(0, 100)], 0
    for wait, value in marks:
        at += wait
        seen.append((at, value))
    path = list(zip(changes, held, strict=True))
    life = vida(
        direction,
        [
            (entry + c * MS, n, str(100 * n), str(100 * n))
            for c, n in zip(changes, held, strict=True)
        ],
        [(entry + t * MS, str(v)) for t, v in seen],
        rates,
    )
    found = liquidaciones(life).instantes
    for reading in Lectura:
        owed, n, crossed = F(0), first, None
        for ms in range(end + 1):
            mark = next(v for t, v in reversed(seen) if t <= ms)

            def short(n: int, owed: F, mark: int = mark, reading: Lectura = reading) -> bool:
                equity = 100 * n + direction * n * (mark - 100)
                keeps = F(5, 100) * n * (mark if reading.sobre_el_mark else 100)
                return equity - (owed if reading.en_el_margen else 0) <= keeps

            # what was paid until this ms is looked at first with the mark of until then
            old = next((v for t, v in reversed(seen) if t < ms), mark)
            bad = short(n, owed, old) or short(n, owed)
            for change, left in path[1:]:
                if change == ms:
                    owed, n = owed * left / n if n else F(0), left
                    bad |= n > 0 and short(n, owed)
            if bad:
                crossed = ms
                break
            owed += direction * n * F(pace[ms >= offset], 10)
        given_at = found[reading]
        got = None if given_at is None else ceil((given_at - entry) / MS)
        if got is not None and got > end:
            got = None
        assert got == crossed, f"KS8 | {reading}: {given_at}"
    assert [b.instante >= a.instante for a, b in pairwise(life.estados)]


@settings(max_examples=300, deadline=None)
@given(
    direction=st.sampled_from((1, -1)),
    marks=st.lists(st.tuples(st.integers(1, 50), st.integers(3, 198)), min_size=1, max_size=9),
    blind=st.sets(st.integers(0, 4), min_size=1, max_size=3),
    rate=st.integers(-3000, 3000),
    lasts=st.integers(61, 299),
    closes=st.integers(1, 60),
)
def test_a_blind_minute_never_vouches_for_what_its_marks_deny(
    direction: int, marks: list[tuple[int, int]], blind: set[int], rate: int, lasts: int,
    closes: int,
) -> None:  # fmt: skip
    """With all the marks a life is known. Without those of some minutes, and with their candles,
    it is the same one or it is not measured."""
    at, seen = 0, [(T, "100")]
    for wait, value in marks:
        at += wait
        seen.append((T + at * S, str(value)))
    end = T + lasts * S
    states = [(T, 2, "200", "200"), (T + closes * S, 1, "100", "100"), (end, 0, "0", "0")]
    rates = {T: Tasa(T, D(rate) / 100, D(rate))}
    whole = liquidaciones(vida(direction, states, seen, rates))
    holes, left = [], [(t, v) for t, v in seen if (t - T) // MINUTO not in blind]
    for i in sorted(blind):
        start, inside = T + i * MINUTO, [D(v) for t, v in seen if (t - T) // MINUTO == i]
        before = [D(v) for t, v in seen if t <= start][-1:]
        holes.append(MinutoCiego(start, (min(inside + before), max(inside + before))))
    partly = liquidaciones(vida(direction, states, left, rates, ciegos=tuple(holes)))
    assert partly.juicio in (whole.juicio, Juicio.SIN_MEDIR), "KS8"
    if partly.juicio is Juicio.ACREDITADA:
        assert whole.instantes == NADIE, "KS8"
