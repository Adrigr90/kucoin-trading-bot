"""What is read of a contract does not depend on the decimal context of who reads it (F5K2-06; 02
§7.12.4 and S47): the contracts of a fraction of a coin, their largest order, the limits of the
funding and the fee of the captured tables."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from kbot.capa import caso, mercado
from kbot.capa.captura import KRAKEN_CONTRACTS, KRAKEN_FEES, identidades, kraken_taker_rate
from kbot.market.reference import contrato
from tests.unit.capa.test_captura_kraken import contratos, indexed, tablas
from tests.unit.sim.test_contexto import CALLERS, caller

pytestmark = pytest.mark.regla("KS1")

AT = datetime(2026, 12, 29, tzinfo=UTC)
PRECS = (1, 3, 28, 80)
PAR = ("FUTURES", "PFXBTUSD")


def check(condition: bool, what: str) -> None:
    if not condition:
        pytest.fail(f"KS1 | {what}")


def always(run: Any) -> Any:
    """What ``run`` gives with the usual context, once it is known that any other gives it too:
    the same digits, and not only the same value."""
    whole = run()
    for prec in PRECS:
        for who in CALLERS:
            try:
                with caller(prec, *who):
                    found = run()
            except Exception as error:  # with the usual one it is read
                pytest.fail(f"KS1 | {prec}, {who}: {type(error).__name__}: {error}")
            check(repr(found) == repr(whole), f"{prec}, {who}: {found}, and not {whole}")
    return whole


class Leida:
    """The rows of one contract, as the base gives them."""

    def __init__(self, step: str, multiplier: str, most: str, cap: str | None = None) -> None:
        self.given = AT, "XBT", D("0.1"), D(step), D(multiplier), None, None, most, most, cap
        self.life = "XBT", D(step), None, None, D(multiplier)

    def row(self, *_: Any) -> tuple[Any, ...]:
        return self.given

    def rows(self, *_: Any) -> list[tuple[Any, ...]]:
        return [(AT, 1, D(0), D("500000.5"), D("0.0123456789"))]

    def execute(self, *_: Any) -> Leida:
        return self

    def fetchone(self) -> tuple[Any, ...]:
        return self.life


@pytest.mark.parametrize(
    ("step", "multiplier", "most", "coins", "orders"),
    [
        ("0.0001", "1", "1234.5", "0.0001", 12_345_000),
        ("0.0001", "1", "1234.56789", "0.0001", 12_345_678),  # the whole ones that fit
        ("0.0003", "1", "1", "0.0003", 3_333),  # a division without end
        ("1E-9", "1.000000001", "7", "1.000000001E-9", 7 * 10**9),
        ("1", "0.001", "1000000", "0.001", 1_000_000),
        ("100", "1", "123456789", "1", 123_456_789),
    ],
)
def test_the_contract_is_the_same_for_every_caller(
    step: str, multiplier: str, most: str, coins: str, orders: int
) -> None:
    read: Any = Leida(step, multiplier, most, "0.0123456789")

    def ask() -> Any:
        return mercado._metadatos(PAR, read, "0.0005", (None, None))

    _, seen, _ = always(ask)
    check(seen.multiplier == D(coins), f"a contract of {seen.multiplier}")
    check(seen.max_order_qty == orders, f"at most {seen.max_order_qty}, and not {orders}")
    check(seen.lot_size == max(1, int(D(step))), f"a lot of {seen.lot_size}")
    limits = seen.funding_rate_cap, seen.funding_rate_floor
    check(limits == (D("0.0123456789"), D("-0.0123456789")), f"the limits {limits}")
    tool = always(lambda: caso._instrumento(read, PAR, AT))
    check(
        (tool.multiplier, tool.por_contrato) == (seen.multiplier, min(D(step), D(1))),
        f"the life counts contracts of {tool}, and the risk of {seen.multiplier}",
    )


@pytest.mark.parametrize(("step", "most"), [("1.5", "3"), ("1", "10.5"), ("1", "1E+400")])
def test_contracts_that_are_not_whole_are_not_read(step: str, most: str) -> None:
    def ask() -> str:
        try:
            read: Any = Leida(step, "1", most)
            return f"read: {mercado._metadatos(PAR, read, None, (None, None))}"
        except mercado._SinForma:
            return "refused"

    check(always(ask) == "refused", f"a step of {step} and at most {most} are read")


def test_the_product_is_exact() -> None:
    found = always(lambda: contrato(D("0.0001"), D("1.23456789012345678901234567890123")))
    check(found == (D("0.0001"), D("0.000123456789012345678901234567890123")), f"{found}")


def test_the_fee_of_the_real_tables_is_the_same_for_every_caller() -> None:
    page = tablas()
    check(always(lambda: kraken_taker_rate(page)) == D("0.0005"), "another fee")
    files = indexed({KRAKEN_FEES: page, KRAKEN_CONTRACTS: contratos("PF_XBTUSD")})
    check(always(lambda: identidades(files)) == {PAR: "0.0005"}, "another identity")
