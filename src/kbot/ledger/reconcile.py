"""The reconciliation (02 §5.8.7): replay every event once, from its request, and compare
its whole group of entries with what was stored.

F5-E1b reads the stored events from PostgreSQL in a ``REPEATABLE READ`` snapshot, in the
order of ``entry_seq``, and gives them here as canonical records (``EventRecord.record()``
plus the stored ``request``); the comparison itself is pure.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from kbot.core import jcs
from kbot.ledger.book import Book, aplicar
from kbot.ledger.entries import EntryError, request_sha256
from kbot.ledger.events import from_request


@dataclass(frozen=True, slots=True)
class Resultado:
    consistente: bool
    event_id: str | None = None
    ordinal: int | None = None
    motivo: str = ""


def stored(record: Any, request: dict[str, Any]) -> dict[str, Any]:
    """A booked event as the database gives it back: its record and its request as JSON."""
    data = dict(record.record())
    data["request"] = json.loads(jcs.canonicalize(request))
    return data


def comprobar(book: Book, saved: dict[str, Any]) -> tuple[Resultado, Book]:
    """One stored event over the book of the previous ones: whether it gives exactly what was
    stored, and the book after it (the same book if it does not)."""
    event_id = saved["event_id"]
    try:
        # F5E1A-04: a request that cannot be canonicalized (a float, say) is a
        # discrepancy too, not an exception.
        same = request_sha256(saved["request"]) == saved["request_sha256"]
    except (ValueError, KeyError, TypeError) as error:
        why = f"the request does not give its hash: {error}"
        return Resultado(False, event_id, None, why), book
    if not same:
        return Resultado(False, event_id, None, "the request does not give its hash"), book
    try:
        event = from_request(saved["dedupe_key"], event_id, saved["request"])
        replayed, after = aplicar(book, event)
    except (EntryError, ValueError, KeyError, TypeError) as error:
        return Resultado(False, event_id, None, f"the event does not apply again: {error}"), book
    again = replayed.record()
    entries, stored_entries = again.pop("entries"), saved["entries"]
    head = {key: saved.get(key) for key in again}
    if head != again:
        return Resultado(False, event_id, None, "the event differs"), book
    for ordinal in range(max(len(entries), len(stored_entries))):
        mine = entries[ordinal] if ordinal < len(entries) else None
        theirs = stored_entries[ordinal] if ordinal < len(stored_entries) else None
        if mine != theirs:
            return Resultado(False, event_id, ordinal, "the entry differs"), book
    return Resultado(True), after


def reconciliar(events: Iterable[dict[str, Any]]) -> Resultado:
    """``consistente``, or the first discrepancy with its event and ordinal."""
    book = Book()
    for saved in events:
        found, book = comprobar(book, saved)
        if not found.consistente:
            return found
    return Resultado(True)
