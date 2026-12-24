"""The ledger of an account, replayed by the process (``02`` §5.8.7 and §7.5.9).

``Seguidor`` is the book of the library after every event read so far, and whether each one gave
exactly what the base stored. A process starts with none, so its first reading replays the whole
ledger; the next ones, only what came after. ``ledger_consistent`` of the snapshot is its result,
and the events the layer builds start from its book.

It is a value: ``al_dia`` gives another one, and the process keeps it only when its transaction is
committed. What a transaction that ends without its commit had read is read again."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import psycopg

from kbot.ledger.book import Book, aplicar
from kbot.ledger.db import (
    CAPITAL_SQL,
    NEW_GROUPS_SQL,
    as_stored,
    payload,
    reconciliar_capital,
)
from kbot.ledger.events import Event
from kbot.ledger.reconcile import Resultado, comprobar


@dataclass(frozen=True)
class Seguidor:
    cuenta: int
    libro: Book = field(default_factory=Book, repr=False)
    hasta: int = 0  # the last entry_seq that was read
    resultado: Resultado = field(default_factory=lambda: Resultado(True))

    def al_dia(self, conn: psycopg.Connection) -> Seguidor:
        """With what was booked after ``hasta``. The account is taken, so nothing else is being
        booked. A discrepancy stays: only a new process, with its whole replay, clears it."""
        if not self.resultado.consistente:
            return self
        rows = conn.execute(NEW_GROUPS_SQL, (self.cuenta, self.hasta)).fetchall()
        book, until = self.libro, self.hasta
        for group, last in rows:
            found, book = comprobar(book, as_stored(group))
            if not found.consistente:
                return replace(self, libro=book, hasta=until, resultado=found)
            until = last
        result = self.resultado
        if self.hasta == 0:
            capital = conn.execute(CAPITAL_SQL, (self.cuenta,)).fetchone()
            result = reconciliar_capital(
                capital[0] if capital else None, [group for group, _ in rows]
            )
        return replace(self, libro=book, hasta=until, resultado=result)

    def evento(self, event: Event) -> dict[str, Any]:
        """An event over this book, as ``ledger.post_event`` receives it. The book stays: the
        event comes back with ``al_dia``, once committed, like any other."""
        return payload(aplicar(self.libro, event)[0])
