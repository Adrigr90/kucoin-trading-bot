"""The accounting date of what the replay books, and the funding of each T_k (02 §7.2.4,
§7.2.5 and §7.2.8): F5E2A-10, F5E2A-11 and F5E2A-16. Rules S24 (engine), S21 (funding) and
S7 (traces)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_CEILING
from decimal import Decimal as D

from kbot.sim.lote import Comision
from kbot.sim.motor import Mercado, TasaFunding, ValorMark
from kbot.sim.posicion import FundingTk, aplicar_suceso, importe_funding
from tests.unit.sim.test_motor import (
    TIEMPOS,
    at,
    market,
    op,
    plan,
    position,
    received,
    run,
)

MIDNIGHT = 43200  # seconds from T0 (12:00) to 00:00 of the next day
FEE = Comision(D("0.001"), "conjunto:prueba")
DAY_1, DAY_2 = date(2026, 12, 11), date(2026, 12, 12)
H = 3600


def _proofs(*ranges: tuple[int, int]):
    return [at(s) for lo, hi in ranges for s in range(lo, hi)]


# F5E2A-10: the ledger books each event at its t_con --------------------------------------


def test_an_entry_executed_before_midnight_and_known_after_is_booked_the_next_day() -> None:
    books = [received("C1", MIDNIGHT - 1)]
    m = market(books=books, proofs=_proofs((MIDNIGHT - 10, MIDNIGHT + 10)))
    pl = replace(plan(target=None), t_d=at(MIDNIGHT - 0.5), comision=FEE)
    sim = run(position(), pl, m, MIDNIGHT + 5)
    entry = sim.asentados[0]
    assert entry.t_eco == at(MIDNIGHT - 0.3) and entry.t_con == at(MIDNIGHT + 0.2), (
        "S24 | executed at 23:59:59.7, known at 00:00:00.2"
    )
    assert entry.eventos and all(e.at == entry.t_con for e in entry.eventos), (
        "S24 | each event of the entry, at its t_con: the accounting date"
    )
    fees = [e.fee for e in entry.eventos if getattr(e, "fee", None) is not None]
    assert fees and all(f.at == entry.t_con for f in fees), "S24 | and its fee with it"
    assert ("p", DAY_2) in sim.posicion.book.res_day and ("p", DAY_1) not in (
        sim.posicion.book.res_day
    ), "S24 | its fee is in the result of the day it is known, not of the day before"


def test_a_stop_exit_known_after_midnight_gives_its_result_to_the_next_day() -> None:
    books = [received("C1", 0), received("C2", MIDNIGHT - 0.5, bid="94.5")]
    proofs = _proofs((0, 10), (MIDNIGHT - 10, MIDNIGHT + 10))
    m = market([op(1, MIDNIGHT - 2.5, "95")], books, proofs)
    sim = run(position(), plan(target=None), m, MIDNIGHT + 5)
    (exit_,) = [a for a in sim.asentados if a.suceso.startswith("stop:")]
    assert exit_.t_eco == at(MIDNIGHT - 0.2) and exit_.t_con == at(MIDNIGHT + 0.3), (
        "S24 | t_x at 23:59:59.8, t_con at 00:00:00.3"
    )
    assert all(e.at == exit_.t_con for e in exit_.eventos), "S24 | booked at its t_con"
    assert sim.posicion.book.res_day.get(("p", DAY_2)) == D("-11") and (
        ("p", DAY_1) not in sim.posicion.book.res_day
    ), "S24 | its -11 is in the day it is known"


def test_a_late_confirmation_moves_only_the_accounting_date() -> None:
    m = market([op(1, 20, "95")], [received("C1", 0), received("C2", 21, bid="94.5")])
    slow = replace(TIEMPOS, c=timedelta(seconds=7))
    from kbot.ledger.book import LedgerError
    from kbot.ledger.entries import EntryError
    from kbot.sim.motor import simular

    try:
        sim = simular(position(), plan(target=None), m, slow, timedelta(seconds=0.1), at(300), 24)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error
    for asentado in sim.asentados:
        assert all(e.at == asentado.t_con for e in asentado.eventos), (
            "S24 | every event at its t_con, with the c of the set"
        )
    (exit_,) = [a for a in sim.asentados if a.suceso.startswith("stop:")]
    assert (exit_.t_eco, exit_.t_con) == (at(22.3), at(29.3)), "S24 | t_x + c, with c = 7 s"


# F5E2A-11: a T_k due without its inputs is kept and the position waits --------------------


def _funding_market(marks=(), funding=(), tks=(), ops=()) -> Mercado:
    return replace(
        market(ops, marks=marks, funding=funding, proofs=_proofs((0, 400))), tks=tuple(tks)
    )


def test_a_t_k_without_its_mark_leaves_the_position_in_suspense_at_t_k() -> None:
    m = _funding_market(funding=[TasaFunding(at(10), D("0.001"))], ops=[op(1, 75, "111")])
    sim = run(position(), plan(), m, 80)
    assert sim.suspenso is not None and sim.pendiente == at(10), (
        "S21 | the T_k is kept, and the position waits at it"
    )
    assert sim.posicion.funding_hasta is None and not sim.posicion.cerrada, (
        "S21 | not settled, and nothing after it is processed (the target at 75 waits)"
    )
    assert not sim.incidente, "S21 | no incident before 24 h"


def test_the_mark_released_later_settles_it_once() -> None:
    marks = [ValorMark(at(10), D("100"), at(12))]
    m = _funding_market(marks, [TasaFunding(at(10), D("0.001"))])
    waiting = run(position(), plan(target=None), m, 11)
    assert waiting.pendiente == at(10) and waiting.posicion.funding_hasta is None, (
        "S21 | before its release it waits"
    )
    done = run(position(), plan(target=None), m, 20)
    funding = [e for a in done.asentados for e in a.eventos if e.name == "funding"]
    assert done.pendiente is None and done.suspenso is None, "S21 | then it goes on"
    assert len(funding) == 1 and done.posicion.funding_hasta == at(10), "S21 | settled once"
    assert funding[0].paid == D("0.2"), "S21 | 0.001 x 2 x 1 x 100, paid by the long"


def test_a_t_k_expected_without_its_rate_is_kept_too() -> None:
    m = _funding_market([ValorMark(at(10), D("100"), at(12))], tks=[at(10)])
    sim = run(position(), plan(target=None), m, 30)
    assert sim.pendiente == at(10) and sim.suspenso is not None, (
        "S21 | the absence of its rate never removes the T_k expected"
    )


def test_two_t_k_settle_in_their_order() -> None:
    marks = [ValorMark(at(10), D("100"), at(12)), ValorMark(at(20), D("100"), at(22))]
    rates = [TasaFunding(at(20), D("0.002")), TasaFunding(at(10), D("0.001"))]
    sim = run(position(), plan(target=None), _funding_market(marks, rates), 40)
    settled = [a.suceso for a in sim.asentados if a.suceso.startswith("funding:")]
    assert settled == ["funding:20261211T120010000000Z", "funding:20261211T120020000000Z"], (
        "S21 | in the order of their T_k (C25): a causal order, never a component"
    )
    assert sim.posicion.funding_hasta == at(20) and not sim.sin_cota, "S21 | up to the last"
    paid = [e.paid for a in sim.asentados for e in a.eventos if e.name == "funding"]
    assert paid == [D("0.2"), D("0.4")], "S21 | each once, with its own rate"


def test_a_zero_amount_settles_the_t_k_without_an_event() -> None:
    m = _funding_market([ValorMark(at(10), D("100"), at(12))], [TasaFunding(at(10), D("0"))])
    sim = run(position(), plan(target=None), m, 20)
    settled = [a for a in sim.asentados if a.suceso.startswith("funding:")]
    assert len(settled) == 1, f"S21 | settled once: {[a.suceso for a in settled]}"
    (zero,) = settled
    assert zero.eventos == () and sim.posicion.funding_hasta == at(10), (
        "S21 | no event, and the T_k is not pending"
    )


def test_a_t_k_still_without_its_mark_after_24_h_opens_an_incident() -> None:
    m = _funding_market(funding=[TasaFunding(at(10), D("0.001"))])
    assert not run(position(), plan(target=None), m, 10 + 24 * H - 1).incidente, (
        "S21 | not before 24 h"
    )
    late = run(position(), plan(target=None), m, 10 + 24 * H)
    assert late.incidente and late.pendiente == at(10), "S21 | at 24 h, still in suspense"


# F5E2A-16: the exact funding and its rounding, in the evidence -----------------------------


def _aplicar(posicion, suceso):
    """A funding event the code under test cannot apply fails S21, not as a bare crash."""
    try:
        return aplicar_suceso(posicion, suceso)
    except (ValueError, ArithmeticError) as error:
        raise AssertionError(f"S21 | the funding is not applied: {error!r}") from error


def _opened(direction: int = 1):
    # The stop on the side of the loss: an entry at or past it triggers it (02 §7.4.6).
    stop = "95" if direction == 1 else "105"
    return run(
        position(direction=direction), plan(stop=stop, target=None), _funding_market(), 5
    ).posicion


def test_the_rounding_of_a_funding_payment_is_in_the_trace() -> None:
    opened = _opened()
    applied = _aplicar(opened, FundingTk("f", at(10), D("1.1E-20"), D("100")))
    assert len(applied.redondeos) == 1, "S7 | the rounding of the payment is in the trace"
    (trace,) = applied.redondeos
    assert (trace.reason, trace.original, trace.result) == ("funding", D("2.2E-18"), D("3E-18")), (
        "S7 | the exact 2.2e-18, paid as 3e-18"
    )
    assert (trace.step, trace.rounding) == (D("1E-18"), ROUND_CEILING), "S7 | its step and rule"
    assert applied.eventos[0].paid == D("3E-18"), "S21 | against the account"


def test_a_receipt_rounds_toward_zero_and_one_to_zero_keeps_its_trace_without_event() -> None:
    short = _opened(direction=-1)
    applied = _aplicar(short, FundingTk("f", at(10), D("1.1E-20"), D("100")))
    assert len(applied.redondeos) == 1, "S7 | the rounding of the receipt is in the trace"
    (trace,) = applied.redondeos
    assert (trace.original, trace.result) == (D("-2.2E-18"), D("-2E-18")), (
        "S7 | a receipt of -2.2e-18 is -2e-18"
    )
    zero = _aplicar(short, FundingTk("f", at(10), D("1E-21"), D("100")))
    assert zero.eventos == () and zero.funding_cero == at(10), "S21 | 0: no event"
    assert len(zero.redondeos) == 1, "S7 | a rounding to 0 is in the trace too"
    (trace0,) = zero.redondeos
    assert (trace0.original, trace0.result) == (D("-2E-19"), D("0")), (
        "S7 | its rounding to 0 stays in the evidence"
    )
    negative = _aplicar(_opened(), FundingTk("f", at(10), D("-1.1E-20"), D("100")))
    assert negative.redondeos[0].result == D("-2E-18"), "S7 | a negative rate pays the short"


def test_a_representable_amount_has_no_rounding_and_the_trace_reaches_the_replay() -> None:
    exact, paid = importe_funding(_opened(), D("0.001"), D("100"))
    assert exact == paid == D("0.2"), "S21 | representable: no rounding"
    marks = [ValorMark(at(10), D("100"), at(12))]
    sim = run(
        position(),
        plan(target=None),
        _funding_market(marks, [TasaFunding(at(10), D("1.1E-20"))]),
        20,
    )
    (settled,) = [a for a in sim.asentados if a.suceso.startswith("funding:")]
    assert [r.original for r in settled.redondeos] == [D("2.2E-18")], (
        "S7 | the trace of the funding reaches what is settled"
    )
