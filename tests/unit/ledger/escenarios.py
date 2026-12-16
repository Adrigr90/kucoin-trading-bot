"""Booked sequences that cover every template, for the ledger in PostgreSQL (F5-E1b).

Each sequence is one paper account: the library books it (``kbot.ledger.aplicar``) and the
tests post its events to ``ledger.post_event``. The event ids carry a prefix, because in the
database they are unique across paper accounts.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.ledger.book import Book, aplicar
from kbot.ledger.entries import EventRecord, Template
from kbot.ledger.events import (
    Apertura,
    CierreFutures,
    CierrePolvo,
    CompraSpot,
    Correccion,
    Event,
    Fee,
    Funding,
    Liberacion,
    Liquidacion,
    MargenFutures,
    Reserva,
    VentaPolvo,
    VentaSpot,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)
CAPITAL = D("10000")
M = D("0.001")


def day(n: int, minute: int = 0) -> datetime:
    return T0 + timedelta(days=n, minutes=minute)


def fee(amount: str, currency: str = "USDT", rate: str = "0.0006") -> Fee:
    return Fee(D(amount), currency, D(rate), "modelo", T0)


class Libro:
    """A paper account booked by the library, event by event."""

    def __init__(self, prefix: str, capital: D = CAPITAL) -> None:
        self.prefix = prefix
        self.book = Book()
        self.records: list[EventRecord] = []
        self.n = 0
        self.post(Apertura(T0, "apertura", capital))

    def key(self) -> str:
        return f"k{self.n + 1}"

    def post(self, event: Event) -> EventRecord:
        self.n += 1
        event = dataclasses.replace(event, event_id=f"{self.prefix}-e{self.n}")
        record, self.book = aplicar(self.book, event)
        self.records.append(record)
        return record


def spot(prefix: str) -> Libro:
    """A buy with its fee in the base asset, a partial sale and a total one with their fees in
    USDT, the residue moved to the dust and the dust sold with its fee; a cancelled rest."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "o1", "p", D("6000")))
    r.post(
        CompraSpot(
            day(0), r.key(), "o1", "p", "BTC", D("0.1"), D("60000"), fee("0.0001", "BTC"), True
        )
    )
    r.post(
        VentaSpot(
            day(0, 1),
            r.key(),
            "p",
            "BTC",
            D("0.05"),
            D("61000"),
            fee("1.83"),
            D("0.0001"),
            D("61000"),
        )
    )
    r.post(
        VentaSpot(
            day(0, 2),
            r.key(),
            "p",
            "BTC",
            D("0.04985"),
            D("61000"),
            fee("1.8"),
            D("0.0001"),
            D("61000"),
        )
    )
    r.post(VentaPolvo(day(1), r.key(), "BTC", D("0.00005"), D("62000"), fee("0.01")))
    r.post(Reserva(day(1), r.key(), "o2", "q", D("100")))
    r.post(Liberacion(day(1), r.key(), "o2", "q", D("100"), True))
    return r


def futuros(prefix: str) -> Libro:
    """A long entry with its fee from the reservation, funding, and two closes with fees."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "o1", "p", D("300.36")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o1",
            "p",
            "XBTUSDTM",
            1,
            M,
            10,
            D("60000"),
            D("300"),
            True,
            fee("0.36"),
        )
    )
    r.post(Funding(day(0, 8), r.key(), "p", D("0.06")))
    r.post(CierreFutures(day(1), r.key(), "p", 5, D("60500"), fee("0.1815")))
    r.post(CierreFutures(day(1, 1), r.key(), "p", 5, D("60400"), fee("0.18")))
    return r


def deficit(prefix: str) -> Libro:
    """RC9 c: a loss beyond the margin without cash: cierre_con_deficit, deficit 20 (D32)."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "oa", "a", D("300")))
    r.post(
        MargenFutures(day(0), r.key(), "oa", "a", "AUSDTM", 1, M, 10, D("60000"), D("300"), True)
    )
    r.post(Reserva(day(0), r.key(), "ob", "b", D("9700")))
    r.post(MargenFutures(day(0), r.key(), "ob", "b", "BUSDTM", 1, M, 1, D("1000"), D("9700"), True))
    r.post(CierreFutures(day(0, 1), r.key(), "a", 10, D("28000")))
    return r


def liquidacion(prefix: str) -> Libro:
    """RC3, the margin lost with its fee; and a short whose funding left its margin negative,
    paid from cash_free at the liquidation (F5E1-03)."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "o1", "p", D("300.36")))
    r.post(
        MargenFutures(
            day(0),
            r.key(),
            "o1",
            "p",
            "XBTUSDTM",
            1,
            M,
            10,
            D("60000"),
            D("300"),
            True,
            fee("0.36"),
        )
    )
    r.post(Liquidacion(day(1), r.key(), "p"))
    r.post(Reserva(day(1), r.key(), "o2", "s", D("100")))
    r.post(
        MargenFutures(day(1), r.key(), "o2", "s", "XBTUSDTM", -1, M, 10, D("60000"), D("100"), True)
    )
    r.post(Funding(day(1, 8), r.key(), "s", D("150")))
    r.post(Liquidacion(day(2), r.key(), "s"))
    return r


def correcciones(prefix: str) -> Libro:
    """F5-E2 (02 §7.2.5 and §7.2.8): a Spot position with nothing tradeable closed to dust
    (cierre_polvo) and corrected with cash; then a Futures loss beyond its margin, without
    cash, corrected into the deficit."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "o1", "p", D("600")))
    r.post(
        CompraSpot(
            day(0), r.key(), "o1", "p", "BTC", D("0.01"), D("60000"), fee("0.00001", "BTC"), True
        )
    )
    r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    r.post(Correccion(day(0, 2), r.key(), "p", "r-p", 2, 1, D("5"), D("0"), D("0"), D("0")))
    r.post(Reserva(day(1), r.key(), "oa", "a", D("300")))
    r.post(
        MargenFutures(day(1), r.key(), "oa", "a", "AUSDTM", 1, M, 10, D("60000"), D("300"), True)
    )
    r.post(Reserva(day(1), r.key(), "ob", "b", D("9095")))
    r.post(MargenFutures(day(1), r.key(), "ob", "b", "BUSDTM", 1, M, 1, D("1000"), D("9095"), True))
    r.post(CierreFutures(day(1, 1), r.key(), "a", 10, D("28000")))
    r.post(Correccion(day(1, 2), r.key(), "a", "r-a", 2, 1, D("100"), D("0"), D("0"), D("0")))
    return r


SEQUENCES: dict[str, Callable[[str], Libro]] = {
    "spot": spot,
    "futuros": futuros,
    "deficit": deficit,
    "liquidacion": liquidacion,
}

# F5-E2: the events that migration 0006 does not admit yet; the 0007 (F5-E2b) adds them,
# and then they join SEQUENCES.
SEQUENCES_F5E2: dict[str, Callable[[str], Libro]] = {"correcciones": correcciones}
ALL_SEQUENCES = SEQUENCES | SEQUENCES_F5E2
# The templates of F5-E2 that ledger.template_rules does not have until the 0007.
PENDING_0007 = frozenset({Template.CORRECCION})


def templates(libro: Libro) -> set[Template]:
    return {entry.template for record in libro.records for entry in record.entries}
