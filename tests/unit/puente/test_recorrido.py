"""The live walk of a signal's trigger (02 §7.4.3): rule P2, each signal ends once, and never
because of a future not yet received."""

from __future__ import annotations

import pytest

from kbot.puente.recorrido import recorrer
from kbot.puente.velas import VelasError, ventana
from kbot.strategies.rules import Outcome
from tests.unit.puente.datos import Prueba, at, closes, estado, estados, fila, senal, velas


def walk(rows, states, corte=None, ficha=None, signal=None):
    held = velas(rows, states, corte or at(10))
    return recorrer(ficha or Prueba(), signal or senal(), held)


def test_a_decision_is_known_when_the_state_of_its_minute_is() -> None:
    r = walk(closes("99", "101"), estados(7))
    assert r.decision is not None and r.decision.outcome is Outcome.DECISION, "P2 | decided"
    assert (r.decision.at, r.decision.trigger_open) == (at(7, 3), at(6)), (
        "P2 | at the recorded_at of the terminal state of the minute 12:06"
    )


def test_a_state_recorded_late_delays_the_decision() -> None:
    states = [*estados(6), estado(6, recorded=40)]
    r = walk(closes("99", "101"), states)
    assert r.decision is not None and r.decision.at == at(7, 40), "P2 | the late state rules"


def test_a_candle_without_its_terminal_state_is_pending_not_expired() -> None:
    r = walk(closes("99"), estados(6))
    assert r.decision is None and r.faltan == (at(6),), (
        "P2 | the minute 12:06 has no state yet: pending, never an expiry"
    )
    waiting = walk(closes("99", "101"), [*estados(6), estado(6, "pendiente_estabilizacion")])
    assert waiting.decision is None, "P2 | a state that is not terminal does not resolve it"


def test_an_absent_minute_expires_at_its_terminal_state_not_at_its_end_plus_the_margin() -> None:
    states = [*estados(6), estado(6, "ausencia_no_verificable")]
    r = walk(closes("99"), states)
    assert r.decision is not None and r.decision.outcome is Outcome.UNUSABLE, "P2 | it expires"
    assert r.decision.at == at(7, 3), "P2 | at its state, 12:07:03, not at 12:07:15"


def test_a_discrepant_minute_expires_at_its_state() -> None:
    rows = [*closes("99"), fila(6, "101")]
    rows[-1] = type(rows[-1])(**{**rows[-1].__dict__, "state": "discrepante"})
    r = walk(rows, [*estados(6), estado(6, "discrepante")])
    assert r.decision is not None and r.decision.outcome is Outcome.UNUSABLE, "P2 | it expires"
    assert r.decision.at == at(7, 3), "P2 | at its state"


def test_a_candle_with_two_bad_minutes_expires_at_the_first_one_known() -> None:
    """15m signal, 5m execution: the first trigger candle, 12:15, lacks 12:16 and 12:18."""
    rows = [fila(m, "99") for m in range(20) if m not in (16, 18)]
    states = [*estados(16), estado(16, "ausencia_no_verificable"), estado(17)]
    states += [estado(18, "ausencia_no_verificable"), estado(19)]
    ficha = Prueba(context="1h", signal="15m", execution="5m", trigger_candles=3)
    signal = senal(written=at(15, 20), timeframe="15m")
    r = walk(rows, states, corte=at(21), ficha=ficha, signal=signal)
    assert r.decision is not None and r.decision.outcome is Outcome.UNUSABLE, "P2 | it expires"
    assert r.decision.at == at(17, 3), "P2 | at the first bad minute known, not at the last"


def test_without_a_trigger_it_ends_only_when_its_k_candles_are_resolved() -> None:
    four = walk(closes("99", "99", "99", "99"), estados(9))
    assert four.decision is None, "P2 | four of five: still pending"
    five = walk(closes("99", "99", "99", "99", "99"), estados(10), corte=at(11))
    assert five.decision is not None and five.decision.outcome is Outcome.NO_TRIGGER, (
        "P2 | the five resolved and none fires: it expires"
    )
    assert five.decision.at == at(10, 3), "P2 | when the last one was known"


def test_a_context_that_no_longer_holds_ends_it_at_a_resolved_candle() -> None:
    r = walk(closes("99"), estados(6), ficha=Prueba(holds=False))
    assert r.decision is not None and r.decision.outcome is Outcome.CONTEXT, "P2 | it expires"
    assert r.decision.at == at(6, 3), "P2 | at the first execution candle"


def test_what_is_beyond_the_cut_is_refused_not_ignored() -> None:
    with pytest.raises(VelasError):
        walk(closes("99", "101"), estados(7), corte=at(7))


def test_the_record_says_what_the_frames_were_made_of() -> None:
    r = walk(closes("99"), estados(6))
    seen = r.vistas
    assert seen is not None and seen.desde == ventana(senal()), "P8 | the window of the signal"
    assert (seen.hasta, seen.huecos) == (at(6), ((seen.desde, at(0)),)), (
        "P8 | up to the last minute resolved, and the ones that were missing"
    )
    other = walk(closes("99"), [*estados(5), estado(5, recorded=4)]).vistas
    assert other is not None and other.sha256 != seen.sha256, "P8 | each recorded_at counts"
    waiting = walk([fila(m, "99") for m in range(5)], estados(5))
    assert (waiting.vistas, waiting.faltan) == (None, (at(5),)), (
        "P8 | before its first candle it needs no frame: only what it lacks"
    )


def _tagged(compute):
    try:
        return compute()
    except Exception as error:
        raise AssertionError(f"P2 | it fails: {type(error).__name__}: {error}") from error


def test_without_rows_the_walk_waits_or_expires_by_its_absent_candle() -> None:
    """F5E4B-03: no row with a terminal state; the frames are not built from a made-up candle.
    The first trigger candle is 12:05."""
    absent = [estado(m, "ausencia_no_verificable") for m in range(5)]
    r = _tagged(lambda: walk([], absent))
    assert r.decision is None and r.faltan == (at(5),), (
        "P2 | pending: its first candle lacks a state"
    )
    r = _tagged(lambda: walk([], [*absent, estado(5, "ausencia_no_verificable")]))
    assert r.decision is not None and r.decision.outcome is Outcome.UNUSABLE, "P2 | it expires"
    assert r.decision.at == at(6, 3), "P2 | at the terminal state of its absent candle"
    assert r.vistas is not None, "P8 | what it saw, without any row"
    with_rows = walk(
        [fila(m, "99") for m in range(5)], [*estados(5), estado(5, "ausencia_no_verificable")]
    )
    assert with_rows.decision is not None and with_rows.decision.at == r.decision.at, (
        "P2 | the same expiry as with the rows before it"
    )
    assert r.faltan == with_rows.faltan, "P8 | the same minutes missing"
