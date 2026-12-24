"""The lives of the account are read exactly, whatever the decimal context of the caller (02
§7.5.16, F5E5B-01). The rows are the ones of the first review, over a connection that always
answers the same."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Context, DecimalException, getcontext
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.capa import foto, vidas
from kbot.capa.foto import Proceso
from kbot.capa.parametros import Conjunto
from kbot.capa.riesgo import canonico
from kbot.core.decimal import accounting
from kbot.risk.gate import Intent, decidir
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import Quote, Quotes, Snapshot, SnapshotError
from tests.unit.capa.contextos import CONTEXTOS, contexto
from tests.unit.risk.support import LIMITS, healthy, params, spot_instrument

pytestmark = pytest.mark.regla("R13")

AT = datetime(2026, 12, 24, 12, tzinfo=UTC)
TTL = timedelta(seconds=60)
SYMBOL, STOP = "XYZ-USDT", D("95.123456789012345678")


class Filas:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class Base:
    """A connection whose lives are always the same: 2 units of Spot and two closes pending."""

    def __init__(self, *pendientes: str) -> None:
        self.rows: Mapping[str, list[tuple[Any, ...]]] = {
            vidas.BALANCES: [
                ("cash_free", None, None, D(10000)),
                ("deficit_simulado", None, None, D("-12.34567890123456789")),
                ("spot_qty", "XYZ", "p", D(2)),
                ("spot_cost", "USDT", "p", D(180)),
            ],
            vidas.ENTRIES: [],
            vidas.CLOSES: [
                (f"c{n}", "p", "f", "v", SYMBOL, 1, D(text)) for n, text in enumerate(pendientes)
            ],
            vidas.POSITIONS: [
                ("p", "SPOT", SYMBOL, "f", "v", 1, AT - timedelta(hours=1), *[None] * 5, STOP, None)
            ],
        }

    def execute(self, sql: str, args: object) -> Filas:
        return Filas(self.rows[sql])


BASE = Base("0.123456789012345678", "0.000000000000000001")
GIVEN = Conjunto(params(reservation_ttl_seconds=60), b"{}", "a" * 40, b"{}", {}, None)
RUN = Proceso("run-1", "evaluation-1", True, True, True, None)
PRICES = {"bid": D("99.9"), "ask": D(100), "last": D(100)}
MARKET = spot_instrument(SYMBOL, bid="99.9", ask="100", step="0.001", atr=None).model_copy(
    update={"quotes": Quotes(**{k: Quote(price=p, observed_at=AT) for k, p in PRICES.items()})}
)


def decided() -> tuple[object, ...]:
    """What is read, its roundings, the snapshot and what the F4 decides over it."""
    trace = Trace()
    found = vidas.leer(BASE, 1, AT, TTL)  # type: ignore[arg-type]
    held = found.reservas(AT, TTL, {}, trace)
    snapshot = Snapshot(
        at=AT,
        account=found.account,
        spot_positions=found.spot,
        reservations=held,
        instruments=(MARKET,),
        health=healthy(),
    )
    text = canonico(snapshot)
    intent = Intent(
        intent_id="close",
        kind="cierre",
        origin="propietario",
        created_at=AT,
        position_id="p",
        quantity=D(2),
    )
    read = Snapshot.model_validate_json(text)
    decision = decidir(read, "cuenta_nueva", (), intent, params(), LIMITS).decision
    return found, held, trace.to_json(), text, decision.result, decision.quantity


def test_the_lives_do_not_depend_on_the_context_of_the_caller() -> None:
    try:
        expected = decided()
        for given in CONTEXTOS:
            with contexto(*given):
                same = decided()
            assert same == expected, f"in the context {given}: {same}, and not {expected}"
    except DecimalException as error:
        raise AssertionError(f"it depends on the context of the caller: {error!r}") from error
    found, held, _, _, result, quantity = expected
    assert isinstance(found, vidas.Vidas) and isinstance(held, tuple)
    assert found.account.deficit == D("12.34567890123456789"), "what is owed, exact"
    assert found.spot[0].close_reserved == D("0.123456789012345679"), "what is pending, exact"
    assert held[0].exposure == D("11.743636534926078247"), "its exposure, rounded up once"
    assert (result, quantity) == ("aprobada", D("1.876")), "what is left, down to the step"


def test_the_whole_snapshot_is_read_in_the_accounting_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(foto, "_leer", lambda *args: getcontext().copy())
    with accounting():
        wanted = getcontext().copy()
    for given in CONTEXTOS:
        with contexto(*given):
            found: Any = foto.leer(BASE, 1, AT, GIVEN, RUN, (), Trace())  # type: ignore[arg-type]
        assert isinstance(found, Context) and repr(found) == repr(wanted), f"{given}: {found!r}"


def test_an_amount_out_of_the_accounting_domain_leaves_no_snapshot() -> None:
    """Two amounts whose sum has more than 80 digits: it is said, and nothing is rounded."""
    base: Any = Base("1E+70", "1E-18")
    try:
        read: object = vidas.leer(base, 1, AT, TTL)
    except (ArithmeticError, ValueError) as error:
        read = type(error).__name__
    assert read == "Inexact", f"rounded: {read}"
    try:
        foto.leer(base, 1, AT, GIVEN, RUN, (), Trace())
    except SnapshotError as error:
        said = str(error)
    except DecimalException as error:
        said = f"{error!r}, and not a snapshot without its form"
    assert said == "out of the accounting domain: Inexact", said
