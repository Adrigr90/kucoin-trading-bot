"""The management of a position (02 §7.4.6 and §7.4.7): rules P5 (the stop only gets closer),
P6 (each cause gives one effect, with its deterministic key) and the target of F5E4-08.

The position entered in the minute 12:07; its 5m candles are 12:05 (it contains the entry)
and the next ones. Both the invalidation and the trailing look at 5m candles here."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import (
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Inexact,
    Rounded,
    localcontext,
)
from decimal import Decimal as D
from fractions import Fraction

from kbot.puente.gestion import Vida, canonica, gestionar, inicio, registrar
from kbot.puente.senales import PuenteError, Registro, SenalLeida, Version
from kbot.puente.velas import Velas, VelasError, segun, ventana
from kbot.risk.closes import close_quantity
from kbot.risk.gate import Intent
from kbot.risk.quantize import Trace, exact_text
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Libro, Nivel
from kbot.sim.motor import MotorError
from kbot.strategies.rules import Check, Trail
from tests.unit.puente.datos import (
    MARKET,
    SYMBOL,
    Prueba,
    at,
    estado,
    estados,
    fila,
    senal,
    velas,
)
from tests.unit.risk.support import AT, snapshot, spot_instrument
from tests.unit.risk.support import spot_position as gate_position
from tests.unit.risk.test_gate_and_states import decide
from tests.unit.sim.test_gestion import ETH, cierre, spot_plan, spot_position
from tests.unit.sim.test_motor import at as sim_at
from tests.unit.sim.test_motor import market, received, run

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
    cut = e - timedelta(seconds=15)
    held = velas([fila(m, "100") for m in range(minutes)], estados(minutes), cut)
    return gestionar(v or vida(), ficha, D(open_), D(stop), held, e, e, cut)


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
    for rows, states in ((range(17), 16), (range(16), 17)):
        try:
            _manage(Gestora(), [fila(m, "100") for m in rows], estados(states))
        except VelasError:
            continue
        raise AssertionError(f"P6 | {len(rows)} rows, {states} states: beyond the cut, refused")
    e = at(16, 30)
    later = velas([fila(m, "100") for m in range(17)], estados(17), at(17, 15))
    try:
        gestionar(vida(), Gestora(), D("1"), D("90"), later, e, e, e - timedelta(seconds=15))
    except PuenteError:
        return
    raise AssertionError("P6 | candles read up to another cut: refused")


class Vista(Gestora):
    """A card that keeps the P_e it was given."""

    def __init__(self, fixed=None) -> None:
        super().__init__(fixed=fixed)
        self.vistas: list[float] = []

    def entry_target(self, signal, entry, stop):
        self.vistas.append(entry)
        return self._fixed


def test_the_p_e_of_the_card_does_not_depend_on_the_callers_decimal_context() -> None:
    """F5E4B-02: 301/3 is not finite in decimal; the card gets the nearest float to it."""
    nearest = float(Fraction(301, 3))
    outer = [
        Context(prec=prec, rounding=rounding, traps=traps)
        for prec in (3, 28, 60, 80)
        for rounding in (ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_DOWN, ROUND_CEILING)
        for traps in ([], [Inexact, Rounded])
    ]
    for ctx in outer:
        card = Vista(fixed=110.0)
        with localcontext(ctx):
            r = inicio(card, leida(), "p1", (D("301"), D("3")), D("95"), D("0.1"), at(7, 1))
            passed = inicio(
                Vista(fixed=100.3), leida(), "p1", (D("301"), D("3")), D("95"), D("0.1"), at(7, 1)
            )
        assert card.vistas == [nearest], f"P6 | the nearest float to 301/3 ({ctx.prec})"
        assert r.objetivo == D("110") and r.efecto is None and r.redondeo is None, (
            "P6 | the target, untouched by the context"
        )
        assert passed.efecto is not None and passed.efecto.clave == "cierre:p1:objetivo_pasado", (
            "P6 | 100.3 is passed against 100.33..., exactly"
        )


def test_a_trailing_level_of_any_scale_keeps_its_exact_value() -> None:
    """F5E4B-01: a card computes in float; 95.1 is exact with 45 decimals."""
    for d, stop, level in ((1, "90", 95.1), (-1, "110", 104.9)):
        g = manage(Gestora(trail={at(5): level}), v=vida(d), stop=stop)
        (efecto,) = g.efectos
        exact = D(level)
        assert efecto.intent.new_stop == exact, "P5 | the exact level, not quantized"
        assert efecto.clave == f"acercar_stop:p1:20261217T120500Z:{exact_text(exact)}", (
            "P6 | its key with the exact level"
        )
        assert canonica(efecto.intent) == efecto.canonica, "P6 | its canonical request"
        assert exact_text(exact) in efecto.canonica, "P6 | the request carries the exact level"
        again = manage(Gestora(trail={at(5): level}), v=vida(d), stop=stop).efectos[0]
        assert (again.clave, again.canonica) == (efecto.clave, efecto.canonica), (
            "P6 | a retry repeats the key and the request byte for byte"
        )
        back = Intent.model_validate(efecto.intent.model_dump())
        assert back == efecto.intent and canonica(back) == efecto.canonica, (
            "P6 | it goes through the F4 contract as it is"
        )


def _manage(card, rows, states, e=None, stop="90", abierta="1"):
    e = e or at(16, 30)
    cut = e - timedelta(seconds=15)
    return gestionar(vida(), card, D(abierta), D(stop), velas(rows, states, cut), e, e, cut)


def _tagged(rule: str, compute):
    """What the code under test raises is a failure of this test's rule, not a bare crash."""
    try:
        return compute()
    except AssertionError:
        raise
    except Exception as error:
        raise AssertionError(f"{rule} | it fails: {type(error).__name__}: {error}") from error


def test_a_time_exit_needs_no_candle() -> None:
    """F5E4B-03: no row at all; the time already reached still gives its one cierre."""
    g = _tagged("P6", lambda: _manage(Gestora(limit=at(8)), [], []))
    (efecto,) = g.efectos
    assert efecto.clave == "cierre:p1:tiempo", "P6 | the cierre of the time, without candles"
    assert g.lectura.vistas is None and at(5) in g.lectura.faltan, "P8 | what it lacked"


def test_resolved_candles_without_any_row_wait_for_their_prices() -> None:
    """F5E4B-03: every minute absent; the candles that need prices are recorded, not looked at."""
    absent = [estado(m, "ausencia_no_verificable") for m in range(15)]
    card = Gestora(invalid={at(5)}, trail={at(10): 95.0})
    g = _tagged("P6", lambda: _manage(card, [], absent))
    assert g.efectos == () and g.vida.procesadas == frozenset(), "P6 | nothing yet: they wait"
    assert ("invalidacion", at(5)) in g.lectura.sin_precio, "P8 | recorded as without prices"
    assert ("arrastre", at(10)) in g.lectura.sin_precio, "P8 | the trailing one too"
    assert g.lectura.vistas is not None, "P8 | what it saw: states without any row"


def test_the_management_replays_from_its_manifest() -> None:
    """F5E4B-04 (P8): no new signal; the state of 12:14 is confirmed after the reading with a
    recorded_at before its cut. The replay takes the manifest, not all that now meets the cut."""
    rows = [fila(m, "100") for m in range(15)]
    card = Gestora(trail={at(10): 95.0})
    first = _manage(card, rows, estados(14))
    assert first.efectos == () and first.lectura.faltan == (at(14),), "P8 | 12:10 still pending"
    assert first.lectura.comprobadas == (("invalidacion", at(5)), ("arrastre", at(5))), (
        "P8 | the candles looked at without an effect"
    )
    later = estados(15)
    naive = _manage(Gestora(trail={at(10): 95.0}), rows, later)
    assert naive.efectos != (), "P8 | all that now meets the cut would resolve 12:10"
    read = first.lectura
    assert read.vistas is not None, "P8 | what its frames were made of"
    e, cut = at(16, 30), at(16, 15)
    empty = Velas(MARKET, SYMBOL, ventana(senal()), ())
    held = _tagged("P8", lambda: segun(empty, [read.vistas], read.faltan, rows, later, cut))
    again = gestionar(vida(), card, D("1"), D("90"), held, e, e, cut)
    assert again == first, "P8 | the manifest is enough to replay"
    record = registrar(Registro(at(16, 30), at(16, 30), at(16, 15), True), {"p1": first})
    assert record.posiciones == (("p1", first.lectura),), "P8 | in the record of the evaluation"


def test_a_spot_cierre_of_the_bridge_goes_through_the_gate_and_the_simulator() -> None:
    """F5E4B-05: the bridge asks for all that is open (0.999); the gate's close_quantity
    authorizes 0.99; the simulator sells 0.99 and the 0.009 left goes to dust, also when the
    depth of the first book needs two attempts."""
    g = _tagged("P6", lambda: _manage(Gestora(limit=at(8)), [], [], abierta="0.999"))
    asked = g.efectos[0].intent
    assert (asked.kind, asked.quantity) == ("cierre", D("0.999")), "P6 | all that is open"
    authorized = close_quantity(asked.quantity, D("0.999"), D("0"), ETH.step, Trace())
    assert authorized == D("0.99"), "P6 | the gate rounds the cierre down to the step"
    thin = LibroRecibido(
        Libro("C2", (Nivel(D("99"), D("0.5")),), (Nivel(D("100"), D("50")),)), sim_at(29), True
    )
    for books in ([received("C1", 0)], [received("C1", 0), thin, received("C3", 40)]):
        try:
            sim = run(spot_position(), spot_plan(str(authorized)), market(books=books))
        except MotorError as error:
            raise AssertionError(f"P6 | the authorized cierre refused ({error})") from error
        sold = [e for a in sim.asentados for e in a.eventos if type(e).__name__ == "VentaSpot"]
        assert sim.posicion.cerrada and sum(e.q for e in sold) == D("0.99"), "P6 | 0.99 sold"
        assert sold[-1].min_base == D("0.01"), "P6 | and 0.009 to dust"


def test_a_spot_life_below_a_step_closes_by_dust_through_the_gate() -> None:
    """F5E4B-05 (residual): an entry of 0.01 leaves 0.00999. The bridge asks for all of it; the
    real gate answers nada_que_cerrar; the cierre of 0 closes the life by dust, with no sale."""
    g = _tagged("P6", lambda: _manage(Gestora(limit=at(8)), [], [], abierta="0.00999"))
    (efecto,) = g.efectos
    asked = efecto.intent
    position = gate_position(q="0.00999", cost="29.97", position_id=asked.position_id)
    foto = snapshot((spot_instrument(step="0.01"),), spot_positions=(position,))
    # The bridge's own request, on the gate's Spot instrument of the snapshot.
    intent = asked.model_dump(exclude_none=True) | {"created_at": AT, "symbol": "ETH-USDT"}
    decision = decide(foto, intent).decision
    assert (decision.result, decision.reason) == ("rechazada", "nada_que_cerrar"), (
        "P6 | the gate authorizes nothing: there is nothing to sell"
    )
    small = replace(spot_plan(), aprobada=D("0.01"))
    dust = replace(small, salidas=(replace(cierre(30), cantidad=D("0")),))
    sim = _tagged("P6", lambda: run(spot_position(), dust, market()))
    events = [type(e).__name__ for a in sim.asentados for e in a.eventos]
    assert sim.posicion.cerrada and "VentaSpot" not in events, "P6 | closed with no sale"
    assert events.count("CierrePolvo") == 1, "P6 | by one cierre_polvo"
    assert run(spot_position(), dust, market()) == sim, "P6 | the same again"
    again = _manage(Gestora(limit=at(8)), [], [], abierta="0.00999").efectos[0]
    assert (again.clave, again.canonica) == (efecto.clave, efecto.canonica), "P6 | one identity"
