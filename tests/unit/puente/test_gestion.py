"""The management of a position (02 §7.4.6 and §7.4.7): rules P5 (the stop only gets closer),
P6 (each cause gives one effect, with its deterministic key) and the target of F5E4-08.

The position entered in the minute 12:07; its 5m candles are 12:05 (it contains the entry)
and the next ones. Both the invalidation and the trailing look at 5m candles here."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

from kbot.puente.gestion import Vida, canonica, gestionar, inicio
from kbot.puente.senales import PuenteError, SenalLeida, Version
from kbot.strategies.rules import Check, Trail
from tests.unit.puente.datos import OBS, Prueba, at, estados, fila, senal

FIVE = timedelta(minutes=5)


class Gestora(Prueba):
    def __init__(self, invalid=(), trail=None, limit=None, fixed=None) -> None:
        super().__init__()
        self._invalid, self._trail, self._limit, self._fixed = (
            set(invalid),
            trail or {},
            limit,
            fixed,
        )

    def invalidation(self, frames, signal, open_time):
        return Check(open_time + FIVE, open_time in self._invalid)

    def trailing(self, frames, signal, open_time):
        level = self._trail.get(open_time)
        return Trail(open_time + FIVE, level) if level is not None else None

    def time_limit(self, entry_minute):
        return self._limit

    def entry_target(self, signal, entry, stop):
        return self._fixed


def leida(d: int = 1) -> SenalLeida:
    return SenalLeida("s1", senal(d), Version("tendencia", "h", "c", "tendencia@1"), at(5, 20))


def vida(d: int = 1) -> Vida:
    return Vida("p1", leida(d), at(7))


def manage(ficha, v=None, minutes=15, e=None, stop="90", open_="1"):
    e = e or at(minutes + 1, 30)
    rows = [fila(m, "100") for m in range(minutes)]
    return gestionar(
        v or vida(),
        ficha,
        D(open_),
        D(stop),
        rows,
        estados(minutes),
        OBS,
        e,
        e,
        e - timedelta(seconds=15),
    )


# The target at the entry (F5E4-08).


def test_a_target_from_p_e_already_passed_is_a_cierre_even_if_the_tick_would_save_it() -> None:
    """0.6 at 100 and 0.4 at 101: P_e = 100.4; a fixed target of 100.3 is passed."""
    r = inicio(Gestora(fixed=100.3), leida(), "p1", (D("100.4"), D("1")), D("95"), D("1"), at(7, 1))
    assert r.objetivo is None and r.efecto is not None, "P6 | no target: a cierre"
    assert r.efecto.clave == "cierre:p1:objetivo_pasado", "P6 | its key"
    assert (r.efecto.intent.kind, r.efecto.intent.quantity) == ("cierre", D("1")), "P6 | all of it"
    short = inicio(
        Gestora(fixed=100.5), leida(-1), "p1", (D("100.4"), D("1")), D("105"), D("1"), at(7, 1)
    )
    assert short.efecto is not None and short.efecto.clave == "cierre:p1:objetivo_pasado", (
        "P6 | its symmetric short"
    )
    equal = inicio(
        Gestora(fixed=100.5), leida(), "p1", (D("201"), D("2")), D("95"), D("1"), at(7, 1)
    )
    assert equal.efecto is not None, "P6 | a source equal to P_e is passed"


def test_a_valid_target_is_quantized_once_away_from_the_entry() -> None:
    r = inicio(
        Gestora(fixed=105.25), leida(), "p1", (D("100"), D("1")), D("95"), D("0.5"), at(7, 1)
    )
    assert r.objetivo == D("105.5") and r.efecto is None, "P6 | up for a long, with its trace"
    assert r.redondeo is not None and r.redondeo.result == D("105.5"), "P6 | the trace"
    short = inicio(
        Gestora(fixed=94.75), leida(-1), "p1", (D("100"), D("1")), D("105"), D("0.5"), at(7, 1)
    )
    assert short.objetivo == D("94.5"), "P6 | down for a short"


def test_a_short_target_that_falls_to_zero_is_not_representable() -> None:
    r = inicio(Gestora(fixed=0.4), leida(-1), "p1", (D("1"), D("1")), D("2"), D("1"), at(7, 1))
    assert r.efecto is not None and r.efecto.clave == "cierre:p1:objetivo_no_representable", (
        "P6 | the tick never moves an invalid level"
    )


# The periodic causes.


def test_an_invalidation_of_a_resolved_candle_is_one_cierre() -> None:
    g = manage(Gestora(invalid={at(5)}))
    (efecto,) = g.efectos
    assert efecto.clave == "cierre:p1:invalidacion:20261217T120500Z", "P6 | its key"
    assert efecto.intent.quantity == D("1") and efecto.canonica == canonica(efecto.intent), (
        "P6 | all that is open, with its canonical request"
    )
    again = manage(Gestora(invalid={at(5)}), v=g.vida, e=at(16, 45))
    assert again.efectos == () and again.causas == (), "P6 | a candle is looked at once"


def test_a_candle_with_a_minute_still_pending_waits() -> None:
    g = manage(Gestora(invalid={at(5)}), minutes=9, e=at(10, 30))
    assert g.efectos == () and (("invalidacion", at(5)) not in g.vida.procesadas), "P6 | not yet"
    later = manage(Gestora(invalid={at(5)}), v=g.vida, minutes=10, e=at(11, 30))
    assert len(later.efectos) == 1, "P6 | once resolved"


def test_the_trailing_causes_of_an_evaluation_give_one_closer_stop() -> None:
    """A long with its stop at 90 and the proposals 95 and 105, in both orders."""
    for trail in ({at(5): 95.0, at(10): 105.0}, {at(5): 105.0, at(10): 95.0}):
        g = manage(Gestora(trail=trail))
        (efecto,) = g.efectos
        assert efecto.intent.new_stop == D("105"), "P5 | the closest of all"
        assert efecto.clave == "acercar_stop:p1:20261217T120500Z,20261217T121000Z:105", (
            "P6 | the candles it reduces and its exact level"
        )
    assert manage(Gestora(trail={at(5): 85.0})).efectos == (), "P5 | never farther"


def test_a_cierre_and_a_trailing_in_one_evaluation_give_only_the_cierre() -> None:
    g = manage(Gestora(invalid={at(10)}, trail={at(5): 95.0}))
    (efecto,) = g.efectos
    assert efecto.intent.kind == "cierre", "P6 | the cierre"
    assert {c.tipo for c in g.causas} == {"invalidacion", "arrastre"}, "P6 | both recorded"


def test_the_time_comes_first_in_the_canonical_order_and_a_second_cierre_is_not_asked() -> None:
    g = manage(Gestora(invalid={at(5)}, limit=at(8)))
    (efecto,) = g.efectos
    assert efecto.clave == "cierre:p1:tiempo", "P6 | the time before the invalidation"
    assert [c.tipo for c in efecto.causas] == ["tiempo", "invalidacion"], "P6 | both with it"
    later = manage(Gestora(invalid={at(10)}, limit=at(8)), v=g.vida, minutes=15, e=at(16, 45))
    assert later.efectos == () and g.vida.cierre == "cierre:p1:tiempo", (
        "P6 | a cause with a cierre already asked is recorded without effect"
    )


def test_a_closed_position_is_not_managed() -> None:
    assert manage(Gestora(invalid={at(5)}), open_="0").efectos == (), "P6 | nothing open"


def test_a_candle_or_a_state_beyond_the_cut_is_refused() -> None:
    e = at(16, 30)
    for rows, states in ((range(17), 16), (range(16), 17)):
        try:
            gestionar(
                vida(),
                Gestora(),
                D("1"),
                D("90"),
                [fila(m, "100") for m in rows],
                estados(states),
                OBS,
                e,
                e,
                e - timedelta(seconds=15),
            )
        except PuenteError:
            continue
        raise AssertionError(f"P6 | {len(rows)} rows, {states} states: beyond the cut, refused")
