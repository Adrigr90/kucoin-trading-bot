"""From the signals to the entry intents (02 §7.4.2 to §7.4.5, §7.4.7).

Rules of §7.4.10: P1 nothing decided late or in a lost evaluation goes on; P2 each signal
has one terminal result; P3 any permutation of an eligible set gives the same; P4 at most
one position per instrument; P6 each cause gives one effect with its deterministic key; P8
replaying the records gives the same.

The decision of the fixture is at X = 12:07:03 (the state of the minute 12:06); E*(X) is
12:07:30, whose cut is 12:07:15, and its entry is admitted up to 12:07:35."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from kbot.puente.calendario import Calendario
from kbot.puente.senales import (
    VIGENCIA,
    EstadoPuente,
    Lado,
    Lectura,
    Ocupacion,
    PuenteError,
    Referencia,
    SenalLeida,
    Terminal,
    Version,
    evaluar,
)
from kbot.puente.velas import Velas, ventana
from tests.unit.puente.datos import MARKET, SYMBOL, Prueba, at, closes, estados, senal, velas

CAL = Calendario()
INST = (MARKET, SYMBOL)


class Breakout(Prueba):
    family = "breakout"


FICHAS = {
    ("tendencia", "h", "c"): Prueba(),
    ("breakout", "h", "c"): Breakout(),
    ("tendencia", "objetivo", "c"): Prueba(target=0.0),
}


def leida(
    signal_id: str = "s1",
    d: int = 1,
    family: str = "tendencia",
    params: str = "h",
    written=None,
    atr: float = 1.0,
):
    """A signal read; a short written at 12:07:03 fires with the minute 12:05 at that X, and
    with an ATR of 3 its stop is 102, above P_ref."""
    when = written or at(5, 20)
    signal = replace(senal(d, family, when), levels=(("atr", atr), ("disparo", 100.0)))
    return SenalLeida(signal_id, signal, Version(family, params, "c", f"{family}@1"), when)


def lado(states=None, ref: str | None = "100.5", liberaciones=None, e=None) -> Lado:
    reference = Referencia(D(ref), at(7), at(7, 1)) if ref is not None else None
    held = velas(
        closes("99", "101"),
        states if states is not None else estados(7),
        CAL.corte(e or at(7, 30)),
    )
    return Lado(held, reference, liberaciones or {})


def evaluate(senales, e=None, rho=None, side=None, state=None):
    e = e or at(7, 30)
    side = side or lado(e=e)
    lectura = Lectura(e, rho or e + (at(0, 1) - at(0)), tuple(senales), {INST: side})
    return evaluar(state or EstadoPuente(), lectura, FICHAS, CAL)


def states_of(result) -> dict[str, str]:
    return {r.signal_id: r.estado for r in result.resultados}


def test_a_decision_judged_in_its_evaluation_gives_the_entry_intent() -> None:
    out = evaluate([leida()])
    assert states_of(out) == {"s1": "decidida"}, "P2 | decided in E*(X)"
    (entrada,) = out.entradas
    intent = entrada.intent
    assert (entrada.clave, intent.intent_id) == ("entrada:s1", "entrada:s1"), "P6 | its key"
    assert (intent.kind, intent.origin, intent.signal_id) == ("entrada", "estrategia", "s1"), (
        "P6 | the F4 contract"
    )
    assert (intent.stop, intent.direction, intent.strategy_version) == (D(100), 1, "tendencia@1")
    assert intent.created_at == at(7, 31), "P6 | created at rho_n"
    assert (entrada.plazo, entrada.r_est) == (at(7, 35), D("0.5")), "P1 | A(X) and r_est"
    (r,) = out.resultados
    assert (r.d, r.juicio, r.evaluacion) == (at(7, 3), at(7, 30), at(7, 30)), "P1 | D and E*(X)"


def test_a_decision_known_only_in_a_later_evaluation_is_late() -> None:
    """The state of 12:06 has an old recorded_at but was confirmed after the first reading."""
    first = evaluate([leida()], side=lado(estados(6)))
    assert first.resultados == () and "s1" in first.estado.pendientes, "P2 | pending"
    late = evaluate([leida()], e=at(7, 45), state=first.estado)
    assert states_of(late) == {"s1": "tarde"} and late.entradas == (), (
        "P1 | known after E*(X): tarde, no intent"
    )


def test_a_decision_whose_evaluation_was_lost_is_not_evaluated() -> None:
    lost = evaluate([leida()], rho=at(7, 36))
    assert lost.resultados == () and not lost.registro.valida, "P1 | a lost evaluation"
    after = evaluate([leida()], e=at(7, 45), state=lost.estado)
    assert states_of(after) == {"s1": "no_evaluada"} and after.entradas == (), (
        "P1 | E*(X) was lost: no_evaluada, no intent"
    )


def test_the_entry_checks_use_the_last_released_last() -> None:
    assert states_of(evaluate([leida()], side=lado(ref=None))) == {"s1": "sin_referencia"}, (
        "P1 | without P_ref"
    )
    assert states_of(evaluate([leida()], side=lado(ref="100"))) == {"s1": "precio_pasado"}, (
        "P1 | P_ref at the stop"
    )
    targeted = evaluate([leida(params="objetivo")])
    assert states_of(targeted) == {"s1": "precio_pasado"}, "P1 | the target at P_ref"


def test_the_combiner_of_the_f3_on_the_eligible_set() -> None:
    both = evaluate([leida("s1"), leida("s2", family="breakout")])
    assert states_of(both) == {"s1": "decidida", "s2": "posicion_tomada"}, (
        "P4 | one position: the trend first"
    )
    opposite = evaluate(
        [leida("s1"), leida("s2", d=-1, family="breakout", written=at(7, 3), atr=3.0)]
    )
    assert states_of(opposite) == {"s1": "opuestas", "s2": "opuestas"}, "P4 | opposite: none"
    assert opposite.entradas == (), "P4 | and no intent"


def test_the_occupation_goes_from_x_to_its_liberation() -> None:
    held = EstadoPuente(ocupaciones={INST: (Ocupacion("entrada:s0", at(6)),)})
    busy = evaluate([leida()], state=held)
    assert states_of(busy) == {"s1": "ocupado"}, "P4 | occupied from 12:06"
    freed = evaluate([leida()], state=held, side=lado(liberaciones={"entrada:s0": at(7)}))
    assert states_of(freed) == {"s1": "decidida"}, "P4 | freed at 12:07, before X"
    at_x = evaluate([leida()], state=held, side=lado(liberaciones={"entrada:s0": at(7, 3)}))
    assert states_of(at_x) == {"s1": "decidida"}, "P4 | freed at X itself: excluded"
    still = evaluate([leida()], state=held, side=lado(liberaciones={"entrada:s0": at(7, 4)}))
    assert states_of(still) == {"s1": "ocupado"}, "P4 | freed after X"


def test_any_order_of_an_eligible_set_gives_the_same() -> None:
    signals = [leida("s1", family="breakout"), leida("s2"), leida("s3", family="breakout")]
    first = evaluate(signals)
    again = evaluate(list(reversed(signals)))
    assert first == again, "P3 | the same results, intents and record"


def test_replaying_an_evaluation_gives_the_same() -> None:
    assert evaluate([leida()]) == evaluate([leida()]), "P8 | pure"


def test_a_signal_ends_once_and_an_evaluation_never_goes_back() -> None:
    out = evaluate([leida()])
    again = evaluate([leida()], e=at(7, 45), state=out.estado)
    assert again.resultados == () and again.entradas == (), "P2 | read again: nothing new"
    with pytest.raises(PuenteError):
        evaluate([leida()], e=at(7, 30), state=out.estado)


def test_a_signal_that_nobody_can_resolve_ends_with_its_window() -> None:
    """Its D_s is 12:05:20 and the minute 12:06 never has its state."""
    end = VIGENCIA // (at(1) - at(0))
    e = at(5 + end, 30)  # its cut is 5 s before the end of the window
    waits = evaluate([leida()], e=e, side=lado(estados(6), e=e))
    assert waits.resultados == () and "s1" in waits.estado.pendientes, "P2 | it still waits"
    e = at(5 + end, 45)
    over = evaluate([], e=e, side=lado(estados(6), e=e), state=waits.estado)
    assert [(r.estado, r.d, r.decision, r.evaluacion) for r in over.resultados] == [
        ("sin_resolver", None, None, e)
    ], "P2 | its window is over: it ends"
    assert over.entradas == () and over.estado.pendientes == {}, "P1 | and nothing goes on"
    known = evaluate([], e=e, side=lado(e=e), state=waits.estado)
    assert states_of(known) == {"s1": "no_evaluada"}, "P2 | what is known then still counts"


def test_a_signal_before_the_window_is_not_read() -> None:
    e = at(5 + VIGENCIA // (at(1) - at(0)), 45)
    with pytest.raises(PuenteError, match="is not read"):
        evaluate([leida()], e=e, side=lado(e=e))
        raise AssertionError("P2 | a signal whose window was over before it was read")


def test_the_state_keeps_what_a_later_evaluation_can_ask_for() -> None:
    cut, edge = at(7, 15), at(7, 15) - VIGENCIA
    held = EstadoPuente(
        terminales={"old": Terminal("tarde", edge - (at(1) - at(0))), "s0": Terminal("x", edge)},
        validas=frozenset({edge - (at(1) - at(0)), edge, at(7)}),
        ocupaciones={INST: (Ocupacion("entrada:a", at(2), cut), Ocupacion("entrada:b", at(3)))},
    )
    after = evaluate([leida()], state=held, side=lado(liberaciones={"entrada:b": at(7, 16)}))
    assert after.estado.terminales == {
        "s0": Terminal("x", edge),
        "s1": Terminal("ocupado", at(5, 20)),
    }, "P2 | the results of the window"
    assert after.estado.validas == {edge, at(7), at(7, 30)}, "P1 | and its valid evaluations"
    assert after.estado.ocupaciones == {INST: (Ocupacion("entrada:b", at(3), at(7, 16)),)}, (
        "P4 | the occupation of an X after this cut"
    )


def test_the_record_has_what_it_read_and_its_eligible_sets() -> None:
    out = evaluate([leida("s1"), leida("s2", family="breakout")])
    r = out.registro
    assert (r.e, r.rho, r.corte, r.valida) == (at(7, 30), at(7, 31), at(7, 15), True), "P8"
    assert r.senales == ("s1", "s2") and r.elegibles == ((INST, at(7, 3), ("s1", "s2")),), (
        "P8 | the signals read and the eligible set of X"
    )
    (seen,) = r.vistas[INST]
    assert (seen.desde, seen.hasta) == (ventana(senal()), at(7)), "P8 | what its frames saw"
    assert r.faltan == {INST: (at(7),)}, "P8 | the candle after it, still pending"


def test_the_candles_are_those_read_up_to_the_cut_of_the_evaluation() -> None:
    with pytest.raises(PuenteError):
        evaluate([leida()], e=at(7, 45), side=lado(e=at(7, 30)))
        raise AssertionError("P2 | candles read up to another cut: refused")
    unread = Lado(Velas(MARKET, SYMBOL, ventana(senal()), ()))
    with pytest.raises(ValueError, match="nothing was read"):
        evaluate([leida()], side=unread)
        raise AssertionError("P2 | candles not read yet: refused")


def test_an_unknown_version_or_instrument_is_refused() -> None:
    with pytest.raises(PuenteError):
        evaluate([leida(params="otra")])
    with pytest.raises(PuenteError):
        evaluar(
            EstadoPuente(),
            Lectura(at(7, 30), at(7, 31), (leida(),), {}),
            FICHAS,
            CAL,
        )
