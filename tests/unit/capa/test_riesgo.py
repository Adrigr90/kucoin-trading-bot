"""What the cycle of the risk decides without the base (02 §7.5.4, §7.5.6 and §7.5.9)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from fractions import Fraction
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from kbot.capa.libro import Seguidor
from kbot.capa.parametros import Conjunto
from kbot.capa.riesgo import (
    Auditoria,
    Diferencia,
    Partida,
    accion,
    autorizacion,
    aviso,
    canonico,
    efectivo,
    huella,
    intencion,
    motivos,
    rechazo,
)
from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Apertura, Reserva, from_request
from kbot.risk.gate import Intent, decidir
from kbot.risk.snapshot import Dust, Reservation, Snapshot
from kbot.risk.states import evaluar
from tests.unit.risk.support import (
    AT,
    LIMITS,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
    spot_position,
)
from tests.unit.risk.test_gate_and_states import entry, running

P = params()
SECOND = timedelta(seconds=1)
Partidas = tuple[int, str, str]


def whole(atr: float | None = 1.53125) -> Snapshot:
    """A snapshot with something of every kind."""
    return snapshot(
        (
            futures_instrument(atr=atr),
            futures_instrument("ETHUSDTM", bid="2999.9", ask="3000", base_asset="ETH", atr=atr),
            spot_instrument(atr=atr),
        ),
        spot_positions=(spot_position(),),
        futures_positions=(futures_position(),),
        dust=(Dust(asset="ETH", symbol="ETH-USDT", q_dust=D("0.00001"), dust_cost=D("0.02")),),
        reservations=(
            Reservation(
                reservation_id="r-1",
                kind="entrada",
                family="tendencia",
                strategy_version="v",
                symbol="ETHUSDTM",
                direction=1,
                exposure=D("0.01"),
                planned_risk=D("1.000000000000000001"),
                cash_reserved=D("31.5"),
                expires_at=AT + 60 * SECOND,
            ),
        ),
    )


# the record --------------------------------------------------------------------------------


def read_back(text: str) -> Snapshot:
    try:
        return Snapshot.model_validate_json(text)
    except ValidationError as error:
        raise AssertionError(f"what is stored is not read back: {error}") from error


@pytest.mark.regla("R13")
@settings(deadline=None)
@given(st.floats(min_value=0, max_value=1e6, allow_nan=False))
def test_the_snapshot_is_read_back_as_it_was(atr: float) -> None:
    """What the F4 receives is what is stored: the same snapshot, bit for bit, also its ATR."""
    given_, text = whole(atr), canonico(whole(atr))
    back = read_back(text)
    assert (back, canonico(back)) == (given_, text)
    assert [i.atr_1m.value for i in back.instruments if i.atr_1m] == [atr] * 3


@pytest.mark.regla("R13")
def test_the_snapshot_read_back_gives_the_same_evaluation() -> None:
    back = read_back(canonico(whole()))
    before, after = (canonico(evaluar(foto, running(), (), P, LIMITS)) for foto in (whole(), back))
    assert before == after


@pytest.mark.regla("R13")
@pytest.mark.parametrize("text", ["0.1", "1.53125000000000000001", "1e400", "nada"])
def test_an_atr_that_is_not_its_binary_value_is_not_read(text: str) -> None:
    """The stored text says the exact value of the binary number; any other is another ATR."""
    stored_ = canonico(whole())
    assert stored_.count('"1.53125"') == 3
    with pytest.raises(ValidationError):
        Snapshot.model_validate_json(stored_.replace('"1.53125"', f'"{text}"'))


# the state from which an evaluation starts --------------------------------------------------


def stored(text: str, sha256: str | None = None) -> Partidas:
    return 7, text, sha256 or huella(text)


@pytest.mark.regla("R1")
def test_the_state_from_which_an_evaluation_starts() -> None:
    text = canonico(running())
    assert Partida.de(stored(text), False) == Partida(7, text, running())
    assert Partida.de(None, True) == Partida(None, None, "cuenta_nueva")
    assert Partida.de(None, False) == Partida(None, None, "estado_perdido")
    for broken in (stored(text + " ", huella(text)), stored("{}"), stored("no")):
        assert Partida.de(broken, False) == Partida(7, None, "estado_perdido")


@pytest.mark.regla("R1")
def test_where_the_state_that_the_f4_leaves_comes_from() -> None:
    def origin(**changes: Any) -> str:
        return Partida.de(stored(canonico(running(**changes))), False).origen(AT, P)

    assert origin() == "guardado"
    assert origin(e0_at=AT + SECOND) == "estado_perdido"  # after the snapshot (F4E3-17)
    assert Partida.de(None, True).origen(AT, P) == "cuenta_nueva"
    assert Partida.de(None, False).origen(AT, P) == "estado_perdido"


@pytest.mark.regla("R1")
def test_the_same_state_keeps_its_bytes() -> None:
    """The base knows a state without changes by its bytes: another text of the same numbers would
    be a change without its version."""
    text = canonico(running()).replace('"10000"', '"10000.0"')
    start = Partida.de(stored(text), False)
    assert start.estado == running()
    assert start.deja(running()) == text
    assert start.deja(running(version=2)) == canonico(running(version=2))
    assert Partida.de(None, True).deja(running()) == canonico(running())


@pytest.mark.regla("R1")
def test_a_state_to_restore_without_its_form_goes_without_it() -> None:
    text = canonico(running())
    assert accion("a-1", "restablecer_estado", text).restored == running()
    for wrong in ("{}", "no"):
        assert accion("a-1", "restablecer_estado", wrong).restored is None
    assert accion("a-1", "reiniciar_pico", None).restored is None


# the intent ---------------------------------------------------------------------------------


@pytest.mark.regla("R15")
def test_only_the_canonical_request_is_an_intent() -> None:
    intent = Intent.model_validate(entry())
    text = canonico(intent)
    assert intencion(text) == intent
    for other in (
        json.dumps(json.loads(text)),  # with spaces
        text.replace('"59100"', '"59100.0"'),
        text.replace("00:00:00.000001Z", "01:00:00.000001+01:00"),
        '{"intent_id":"i-1","kind":"entrada"}',
    ):
        assert other != text
        assert intencion(other) == json.loads(other)
        found = decidir(whole(), running(), (), intencion(other), P, LIMITS).decision
        assert (found.result, found.reason.split(":")[0]) == ("rechazada", "intencion_invalida")


@pytest.mark.regla("R15")
@pytest.mark.parametrize(
    ("state", "after", "reason"),
    [
        ("registrada", -1, None),
        ("registrada", 0, None),
        ("registrada", 1, "sin_cobertura"),
        ("cubierta", 0, None),
        ("cubierta", 1, "admision_vencida"),
        ("imposible", -1, "cobertura_imposible"),
        ("imposible", 1, "cobertura_imposible"),
        ("lista", 1, None),
        ("decidida", 1, None),
        ("rechazada_capa", 1, None),
    ],
)
def test_the_refusal_of_the_layer(state: str, after: int, reason: str | None) -> None:
    deadline = None if state == "lista" else AT.isoformat()
    view = {"state": state, "deadline": deadline}
    assert rechazo(view, AT + after * timedelta(microseconds=1)) == reason


# the reservation ----------------------------------------------------------------------------

amounts = st.decimals(min_value=D("1e-9"), max_value=D("1e6"), places=18)
rates = st.decimals(min_value=0, max_value=1, places=18)


def sized(exposure: Any, price: Any, fee: Any, slippage: Any) -> Any:
    slip = None if slippage is None else SimpleNamespace(value=slippage)
    return SimpleNamespace(exposure=exposure, entry_price=price, fee=fee, entry_slippage=slip)


@pytest.mark.regla("R15")
@settings(deadline=None)
@given(amounts, amounts, rates, rates)
def test_the_cash_is_the_exact_amount_rounded_up(x: D, p: D, f: D, s: D) -> None:
    exact = Fraction(x) * Fraction(p) * (1 + Fraction(f) + Fraction(s))
    assert 0 <= Fraction(efectivo(sized(x, p, f, s))) - exact < Fraction(1, 10**18)


@pytest.mark.regla("R15")
def test_an_entry_without_its_size_reserves_nothing() -> None:
    whole_ = [D(1), D(100), D("0.001"), D("0.001")]
    assert efectivo(sized(*whole_)) == D("100.2")
    for n in range(4):
        with pytest.raises(ValueError, match="without its size"):
            efectivo(sized(*(None if n == m else v for m, v in enumerate(whole_))))


@pytest.mark.regla("R15")
def test_what_is_authorized_has_ids_of_its_intent() -> None:
    """The same decision asks for the same reservation, position and result, and the one of
    another intent or of another account, for others."""
    foto = snapshot((futures_instrument(),))
    decision = decidir(foto, running(), (), entry(), P, LIMITS).decision
    assert decision.result == "aprobada"

    def asked(account: int = 1, intent_id: str = "i-1") -> dict[str, Any]:
        view = {"intent_id": intent_id, "kind": "entrada", "market": "FUTURES"}
        return autorizacion(opened(account), view, AT, decision)

    first = asked()
    assert first == asked()
    names = ("reservation_id", "position_id")
    for other in (asked(account=2), asked(intent_id="i-2")):
        assert not {first[n] for n in names} & {other[n] for n in names}
        assert first["result"] != other["result"]
    sent = first["event"]
    event = from_request(sent["dedupe_key"], sent["event_id"], sent["request"])
    assert decision.sizing_b2 is not None
    assert (event.amount, event.order) == (efectivo(decision.sizing_b2), first["reservation_id"])  # type: ignore[union-attr]
    assert first["record"] == canonico(decision)


@pytest.mark.regla("R15")
def test_a_rejection_reserves_nothing() -> None:
    foto = snapshot((futures_instrument(),))
    decision = decidir(foto, running(), (), entry(stop="70000"), P, LIMITS).decision
    view = {"intent_id": "i-1", "kind": "entrada", "market": "FUTURES"}
    record = canonico(decision)
    try:
        said = autorizacion(opened(1), view, AT, decision)
    except ValueError as error:
        raise AssertionError(f"what was rejected goes to be reserved: {error}") from error
    assert said == {"intent_id": "i-1", "record": record, "record_sha256": huella(record)}


def opened(account: int) -> Seguidor:
    """The follower of an account with only its apertura."""
    event = Apertura(AT - SECOND, "apertura", D(10_000), event_id="apertura")
    return Seguidor(account, aplicar(Book(), event)[1], 1)


@pytest.mark.regla("R15")
def test_an_event_of_the_layer_does_not_move_its_book() -> None:
    follower = opened(1)
    before = follower.libro
    first = follower.evento(Reserva(AT, "reserva:x", "x", "pos-x", D(5), event_id="reserva:x"))
    assert follower.libro is before
    assert (
        follower.evento(Reserva(AT, "reserva:x", "x", "pos-x", D(5), event_id="reserva:x")) == first
    )


# the reasons --------------------------------------------------------------------------------


def of(motivo: str | None = None) -> Conjunto:
    return Conjunto(P, b"{}", "a" * 40, b"{}", {}, None if motivo else {}, motivo)


CLEAN = Auditoria(desde=7, hasta=9, completa=True, revisadas=2)
DIFFERS = replace(CLEAN, diferencias=(Diferencia("e-1", ("registro", "decision")),))


@pytest.mark.regla("R13")
def test_one_alert_for_each_change_of_the_reasons() -> None:
    quiet = motivos(of(), None, None, CLEAN)
    noisy = motivos(of(), None, {"version": "v2", "sin_cubrir": ["una vida"]}, CLEAN)
    assert aviso(quiet, None, "e") == aviso(quiet, quiet, "e") == aviso(noisy, noisy, "e") == []
    for now, before in ((noisy, None), (noisy, quiet), (quiet, noisy)):
        alerts = aviso(now, before, "e-9")
        assert [(a["kind"], a["identity"]) for a in alerts] == [("alerta", "capa:motivos:e-9")]
        assert json.loads(alerts[0]["data"]) == {"gravedad": "aviso", "motivos": now}
    for grave in (motivos(of("rota"), None, None, CLEAN), motivos(of(), None, None, DIFFERS)):
        alerts = aviso(grave, quiet, "e")
        assert [json.loads(a["data"])["gravedad"] for a in alerts] == ["critica"]


@pytest.mark.regla("R13")
def test_the_reasons_are_read_back_as_they_were() -> None:
    """They are compared with the ones of the last record, so they have the form of its JSON."""
    lectura = SimpleNamespace(
        fuera={("FUTURES", "XBTUSDTM"): "sin_metadatos"},
        sin_comision={("SPOT", "ETH-USDT"): "sin_observacion"},
        sin_reconciliar=("arranque",),
        rotos=("auditoria",),
    )
    found = motivos(of("x"), lectura, {"invalida": "y"}, DIFFERS)  # type: ignore[arg-type]
    assert json.loads(canonico(found)) == found
    assert all(found.values())
