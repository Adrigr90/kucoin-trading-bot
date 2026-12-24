"""What the audit compares, without the base (02 §7.5.1)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.capa.auditoria import Guardada, foto_guardada, revisar
from kbot.capa.riesgo import AVISO, Partida, canonico, huella, identidad_f4, intencion
from kbot.risk.gate import Intent, decidir
from kbot.risk.snapshot import Snapshot
from kbot.risk.states import InvalidSnapshot, OwnerAction, RiskState, evaluar
from tests.unit.risk.support import AT, LIMITS, futures_instrument, params, snapshot
from tests.unit.risk.test_gate_and_states import entry, running

pytestmark = pytest.mark.regla("R14")

P = params()
ID = "6f1c9a52-0000-4000-8000-000000000001"
LAYER = {"auditoria": None, "f4": identidad_f4(), "motivos": {"rotos": []}, "redondeos": []}


def signed(text: str) -> tuple[str, str]:
    return text, huella(text)


def stored(
    foto: Snapshot | InvalidSnapshot | None = None,
    state: RiskState | None = None,
    actions: tuple[OwnerAction, ...] = (),
    intent: str | None = None,
    new: bool = False,
) -> Guardada:
    """An evaluation of the F4 as the layer and the base leave it, with an alert of the layer."""
    taken = foto or snapshot((futures_instrument(),))
    base = None if new else (4, *signed(canonico(state or running())))
    start = Partida.de(base, new)
    decision = None
    if intent is None:
        found = evaluar(taken, start.estado, actions, P, LIMITS)
    else:
        result = decidir(taken, start.estado, actions, intencion(intent), P, LIMITS)
        found, decision = result.evaluation, (intent, signed(canonico(result.decision)))
    left, origin = start.deja(found.state), start.origen(found.at, P)
    effects = tuple((e.kind, e.identity, canonico(dict(e.data))) for e in found.effects)
    return Guardada(
        evaluation_id=ID,
        foto=signed(canonico(taken)),
        registro=signed(canonico({"capa": LAYER, "evaluacion": found})),
        limites=LIMITS.fingerprint(),
        partida=base,
        deja=signed(left),
        origen=origin if origin != "guardado" or left != start.texto else None,
        parametros=canonico(P),
        acciones=tuple(
            (a.audit_id, a.kind, a.restored and canonico(a.restored), r.applied, r.reason)
            for a, r in zip(actions, found.actions, strict=True)
        ),
        efectos=(*effects, ("alerta", AVISO + ID, "{}")),
        repetidos=(),
        decision=decision,
    )


ENTRY = canonico(Intent.model_validate(entry()))
ACTIONS = (
    OwnerAction(kind="reiniciar_pico", audit_id="a-1"),
    OwnerAction(kind="restablecer_estado", audit_id="a-2", restored=running(version=7)),
)
BLIND = InvalidSnapshot(AT, "una vida rota", "run", ID)
CASES: dict[str, Callable[[], Guardada]] = {
    "la misma": stored,
    "una cuenta nueva": lambda: stored(new=True),
    "un estado perdido": lambda: stored(state=running(e0_at=AT + timedelta(seconds=1))),
    "acciones": lambda: stored(actions=ACTIONS),
    "una foto sin forma": lambda: stored(BLIND),
    "una entrada": lambda: stored(intent=ENTRY),
    "un rechazo": lambda: stored(intent=canonico(Intent.model_validate(entry(stop="70000")))),
    "una petición sin forma": lambda: stored(intent='{"intent_id":"i-1","kind":"entrada"}'),
    "una entrada sin forma": lambda: stored(BLIND, intent=ENTRY),
    "un déficit": lambda: stored(snapshot((futures_instrument(),), deficit=D(5))),
}


@pytest.mark.parametrize("case", CASES)
def test_what_the_layer_stores_is_decided_again(case: str) -> None:
    assert revisar(CASES[case](), LIMITS) == ()


def test_an_effect_that_was_applied_already_is_expected_too() -> None:
    found = CASES["un déficit"]()
    kind, name, _ = found.efectos[0]
    later = replace(found, efectos=found.efectos[1:], repetidos=((kind, name),))
    assert revisar(later, LIMITS) == ()
    assert revisar(replace(later, repetidos=()), LIMITS) == ("efectos",)
    unknown = replace(later, repetidos=((kind, name), ("alerta", "otra")))
    assert revisar(unknown, LIMITS) == ("efectos",)


def changed(text: str, old: str, new: str) -> tuple[str, str]:
    assert old in text
    return signed(text.replace(old, new, 1))


@pytest.mark.parametrize(
    ("case", "field", "change", "differs"),
    [
        # another snapshot gives another record, and one with other bytes says it by itself
        ("la misma", "foto", lambda g: signed(g.foto[0] + " "), ("foto",)),
        ("la misma", "foto", lambda g: changed(g.foto[0], '"10000"', '"10001"'),
         ("registro", "estado", "origen")),
        ("la misma", "registro", lambda g: signed(g.registro[0] + " "), ("registro",)),
        ("un estado perdido", "origen", lambda g: "guardado", ("origen",)),
        ("un estado perdido", "origen", lambda g: None, ("origen",)),
        ("un estado perdido", "deja", lambda g: signed(g.deja[0] + " "), ("estado",)),
        ("la misma", "origen", lambda g: "guardado", ("origen",)),
        ("acciones", "acciones", lambda g: (g.acciones[0], (*g.acciones[1][:3], False, "no")),
         ("acciones",)),
        ("un déficit", "efectos", lambda g: g.efectos[1:], ("efectos",)),
        ("un déficit", "efectos", lambda g: ((*g.efectos[0][:2], '{"x":"y"}'), *g.efectos[1:]),
         ("efectos",)),
        ("la misma", "efectos", lambda g: (*g.efectos, ("alerta", "otra", "{}")), ("efectos",)),
        ("una entrada", "decision",
         lambda g: (g.decision[0], changed(g.decision[1][0], "aprobada", "reducida")),
         ("decision",)),
        ("un rechazo", "decision",
         lambda g: (g.decision[0], changed(g.decision[1][0], "rechazada", "aprobada")),
         ("decision",)),
    ],
)  # fmt: skip
def test_each_piece_that_differs_is_named(
    case: str, field: str, change: Callable[[Any], Any], differs: tuple[str, ...]
) -> None:
    given = CASES[case]()
    assert revisar(replace(given, **{field: change(given)}), LIMITS) == differs


@pytest.mark.parametrize("field", ["foto", "registro", "deja", "decision"])
def test_a_text_that_is_not_the_one_of_its_hash(field: str) -> None:
    given = CASES["una entrada"]()
    if field == "decision":
        assert given.decision is not None
        request, (text, sha256) = given.decision
        broken: Any = (request, (text + " ", sha256))
    else:
        text, sha256 = getattr(given, field)
        broken = (text + " ", sha256)
    (said,) = revisar(replace(given, **{field: broken}), LIMITS) or ()
    assert said.endswith("no es el de su huella")


def test_what_cannot_be_decided_again_is_a_difference() -> None:
    """The bytes were evaluated once: if they cannot be now, that is an incident too."""
    for changes in (
        {"parametros": None},
        {"parametros": "{}"},
        {"foto": signed("{}")},
        {"foto": signed("no")},
        {"registro": signed("{}")},
        {"registro": signed("[]")},
        {"decision": ("no", signed("{}"))},
    ):
        said = revisar(replace(stored(), **changes), LIMITS) or ()  # type: ignore[arg-type]
        assert [text.split(":")[0] for text in said] == ["no se puede repetir"], changes


def test_what_other_code_decided_is_not_compared() -> None:
    given = stored()
    layer = canonico(LAYER | {"f4": "0" * 64})
    other = json.loads(given.registro[0]) | {"capa": json.loads(layer)}
    assert revisar(replace(given, registro=signed(canonico(other))), LIMITS) is None
    limits = LIMITS.model_copy(update={"max_risk_per_trade_pct": D("0.25")})
    assert revisar(given, limits) is None
    # but its hashes are looked at first
    broken = replace(given, foto=(given.foto[0], "0" * 64))
    assert revisar(broken, limits) == ("foto: no es el de su huella",)


def test_a_stored_snapshot_is_read_with_its_form() -> None:
    for foto in (snapshot((futures_instrument(),)), BLIND):
        assert foto_guardada(canonico(foto)) == foto
