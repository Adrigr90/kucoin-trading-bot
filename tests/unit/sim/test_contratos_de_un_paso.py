"""The contracts of Kraken (02 §7.12.4): it counts coins, with fractions, and the model whole
contracts, each of one step. What is booked is the same as with the coins."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kbot.ledger.events import CierreFutures, MargenFutures
from kbot.market.reference import por_contrato
from kbot.sim.lote import BID, Comision, Futuros, Libro, Nivel, entrada_futuros, salida_futuros

AT = datetime(2026, 12, 29, tzinfo=UTC)
FEE = Comision(D("0.0005"), "prueba")


@pytest.mark.parametrize(
    ("step", "unit"),
    [("1", "1"), ("100", "1"), ("0.0001", "0.0001"), ("0.1", "0.1"), ("1E+3", "1")],
)
def test_only_a_fraction_of_a_coin_changes_what_a_contract_is(step: str, unit: str) -> None:
    assert por_contrato(D(step)) == D(unit)


def _entra(tool: Futuros, book: Libro, contracts: int, consumo: dict | None = None):  # type: ignore[no-untyped-def, type-arg]
    return entrada_futuros(
        order="o",
        position="p",
        at=AT,
        libro=book,
        consumo=consumo or {},
        futuros=tool,
        direction=1,
        approved=contracts,
        reserved=D("1E+15"),
        comision=FEE,
    )


levels = st.lists(st.integers(1, 5_000_000), min_size=1, max_size=5)


@given(sizes=levels, wanted=st.integers(1, 9_000_000), precision=st.integers(0, 6))
def test_the_same_coins_are_taken_at_the_same_prices(
    sizes: list[int], wanted: int, precision: int
) -> None:
    """The oracle takes coins, level by level, with fractions."""
    step = D(1).scaleb(-precision)
    tool = Futuros("PF_XBTUSD", step, step)
    book = Libro("L", (), tuple(Nivel(D(100 + i), n * step) for i, n in enumerate(sizes)))
    left, expected = Fraction(wanted) * Fraction(step), []
    for level in book.asks:
        coins = min(left, Fraction(level.qty))
        if coins > 0:
            expected.append((level.price, coins))
            left -= coins
    lot = _entra(tool, book, wanted)
    events = [e for e in lot.events if isinstance(e, MargenFutures)]
    taken = [(e.price, Fraction(e.contracts) * Fraction(e.multiplier)) for e in events]
    assert taken == expected, f"KS1 | taken {taken}, and not {expected}"


def test_a_level_gives_only_its_whole_contracts_and_only_once() -> None:
    tool = Futuros("PF_XBTUSD", D("0.01"), D("0.01"))
    book = Libro("L", (Nivel(D(100), D("0.039")), Nivel(D(99), D("0.009"))), ())
    first = salida_futuros(
        order="o",
        position="p",
        at=AT,
        libro=book,
        consumo={},
        futuros=tool,
        direction=1,
        open_contracts=2,
        comision=FEE,
    )
    assert first.consumo == {("L", BID, D(100)): D(2)}
    again = salida_futuros(
        order="q",
        position="p",
        at=AT,
        libro=book,
        consumo=first.consumo,
        futuros=tool,
        direction=1,
        open_contracts=9,
        comision=FEE,
    )
    sold = [e.contracts for e in again.events if isinstance(e, CierreFutures)]
    assert sold == [1], f"a level of 3.9 contracts with 2 taken gave {sold}"
