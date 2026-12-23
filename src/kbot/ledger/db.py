"""The ledger in PostgreSQL (02 §5.8.6 and §5.8.7; F5-E1b).

``payload`` is a booked event as ``ledger.post_event`` receives it and gives it back: every
account by its kind and qualifiers and every label by its kind and position, so the database
never parses a key. ``post`` calls the function. ``stored_events`` reads the events of a paper
account in one ``REPEATABLE READ`` snapshot, without locking, in the order of ``entry_seq``
and in the same form, and ``reconciliar_cuenta`` gives them to the pure reconciliation.

The SQL that builds a group here is the same as the one at the end of ``ledger.post_event``
(migration 0006); a test checks that both give the same group for every event.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from kbot.core import jcs
from kbot.core.decimal import from_canonical, to_canonical
from kbot.ledger.accounts import Account
from kbot.ledger.entries import Entry, EventRecord, LabelKind
from kbot.ledger.reconcile import Resultado, reconciliar

# The message of ledger.post_event for the same key with another request (§8).
CONFLICT = "conflicto_idempotencia"

# One row per event of the paper account, in the order of application.
_GROUP = """
SELECT jsonb_build_object(
    'event_id', e.event_id,
    'kind', e.kind,
    'dedupe_key', e.dedupe_key,
    'request', e.request,
    'request_sha256', e.request_sha256,
    'context', jsonb_build_object(
        'position', e.position_id, 'asset', e.asset, 'order', e.order_id
    ),
    'entries', (
        SELECT jsonb_agg(
            jsonb_build_object(
                'ordinal', j.ordinal,
                'template', j.template,
                'event_at', to_char(j.event_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
                'context', jsonb_build_object(
                    'position', j.position_id, 'asset', j.asset, 'order', j.order_id
                ),
                'postings', COALESCE((
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'kind', a.kind, 'asset', a.asset, 'position', a.position_id,
                            'order', a.order_id, 'unit', p.unit, 'amount', p.amount::text,
                            'label', p.label, 'label_position', p.label_position_id
                        )
                        ORDER BY p.line
                    )
                    FROM ledger.postings p
                    JOIN ledger.accounts a ON a.ledger_account_id = p.ledger_account_id
                    WHERE p.event_id = j.event_id AND p.ordinal = j.ordinal
                ), '[]'::jsonb),
                'closes', COALESCE((
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'kind', a.kind, 'asset', a.asset, 'position', a.position_id,
                            'order', a.order_id, 'unit', a.unit
                        )
                        ORDER BY c.line
                    )
                    FROM ledger.closures c
                    JOIN ledger.accounts a ON a.ledger_account_id = c.ledger_account_id
                    WHERE c.event_id = j.event_id AND c.ordinal = j.ordinal
                ), '[]'::jsonb),
                'rounding', j.rounding,
                'origin_positions', j.origin_positions,
                'deficit', j.deficit::text,
                'incident', j.incident
            )
            ORDER BY j.ordinal
        )
        FROM ledger.journal j
        WHERE j.event_id = e.event_id
    )
)
"""
_ORDER = "(SELECT min(j.entry_seq) FROM ledger.journal j WHERE j.event_id = e.event_id)"
GROUPS_SQL = f"{_GROUP}FROM ledger.events e WHERE e.paper_account_id = %s ORDER BY {_ORDER}"
# The ones after an entry already read, with the last entry of each one. An event without
# entries, which cannot be, would come last and not agree.
_LAST = "(SELECT max(j.entry_seq) FROM ledger.journal j WHERE j.event_id = e.event_id)"
NEW_GROUPS_SQL = (
    f"{_GROUP}, {_LAST} FROM ledger.events e WHERE e.paper_account_id = %s"
    f" AND coalesce({_ORDER} > %s, true) ORDER BY {_ORDER}"
)


class ConflictoIdempotencia(Exception):
    """The same idempotency key with another request (§8)."""


def _account(account: Account) -> dict[str, str | None]:
    return {
        "kind": str(account.kind),
        "asset": account.asset,
        "position": account.position,
        "order": account.order,
    }


def _entry(entry: Entry) -> dict[str, Any]:
    return {
        "ordinal": entry.ordinal,
        "template": str(entry.template),
        "event_at": entry.event_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "context": entry.context.record(),
        "postings": [
            {
                **_account(p.account),
                "unit": p.unit,
                "amount": to_canonical(p.amount),
                "label": str(p.label.kind),
                "label_position": p.label.position,
            }
            for p in entry.postings
        ],
        "closes": [{**_account(account), "unit": account.unit} for account in entry.closes],
        "rounding": [r.record() for r in entry.rounding],
        "origin_positions": list(entry.origin_positions),
        "deficit": to_canonical(entry.deficit),
        "incident": entry.incident,
    }


def payload(record: EventRecord) -> dict[str, Any]:
    """The event as ledger.post_event receives it: its identity, its canonical request and
    its hash, its context and its ordered group."""
    return {
        "event_id": record.event_id,
        "kind": record.kind,
        "dedupe_key": record.dedupe_key,
        "request": json.loads(jcs.canonicalize(record.request)),
        "request_sha256": record.request_sha256,
        "context": record.context.record(),
        "entries": [_entry(entry) for entry in record.entries],
    }


def _key(item: dict[str, Any]) -> str:
    """The canonical key of an account from its parts, as stored: nothing is validated here,
    so a corrupt row shows as a discrepancy of the reconciliation, not as an error."""
    parts = [item.get("kind"), item.get("asset"), item.get("position"), item.get("order")]
    return ":".join(str(part) for part in parts if part is not None)


def as_stored(group: dict[str, Any]) -> dict[str, Any]:
    """A stored group in the form of ``reconcile.stored()``: the record of the event, with the
    keys of its accounts and the text of its labels, and its request."""
    event_id = group.get("event_id")
    return {
        "event_id": event_id,
        "kind": group.get("kind"),
        "dedupe_key": group.get("dedupe_key"),
        "request_sha256": group.get("request_sha256"),
        "context": group.get("context"),
        "request": group.get("request"),
        "entries": [
            {
                "event_id": event_id,
                "ordinal": entry.get("ordinal"),
                "template": entry.get("template"),
                "event_at": entry.get("event_at"),
                "context": entry.get("context"),
                "postings": [
                    {
                        "account": _key(p),
                        "unit": p.get("unit"),
                        "amount": p.get("amount"),
                        "label": (
                            p.get("label_position")
                            if p.get("label") == LabelKind.POSICION
                            else p.get("label")
                        ),
                    }
                    for p in entry.get("postings") or []
                ],
                "closes": [_key(item) for item in entry.get("closes") or []],
                "rounding": entry.get("rounding"),
                "origin_positions": entry.get("origin_positions"),
                "deficit": entry.get("deficit"),
                "incident": entry.get("incident"),
            }
            for entry in group.get("entries") or []
        ],
    }


def post(conn: psycopg.Connection, paper_account_id: int, record: EventRecord) -> dict[str, Any]:
    """Book the event: its group as stored, also when the same request comes again."""
    try:
        row = conn.execute(
            "SELECT ledger.post_event(%s, %s)", (paper_account_id, Jsonb(payload(record)))
        ).fetchone()
    except psycopg.errors.RaiseException as error:
        if error.diag.message_primary == CONFLICT:
            raise ConflictoIdempotencia(error.diag.message_detail or CONFLICT) from error
        raise
    if row is None or not isinstance(row[0], dict):
        raise RuntimeError("ledger.post_event gave no group")
    return row[0]


CAPITAL_SQL = "SELECT capital FROM trading.paper_accounts WHERE paper_account_id = %s"


def stored_account(
    conn: psycopg.Connection, paper_account_id: int
) -> tuple[Decimal | None, list[dict[str, Any]]]:
    """The capital of the paper account (None if it does not exist) and every event of it, in
    the order of entry_seq, both in one REPEATABLE READ READ ONLY snapshot (F5E1B-03). The
    connection must not be inside a transaction."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        account = conn.execute(CAPITAL_SQL, (paper_account_id,)).fetchone()
        rows = conn.execute(GROUPS_SQL, (paper_account_id,)).fetchall()
    return (account[0] if account else None), [row[0] for row in rows]


def stored_events(conn: psycopg.Connection, paper_account_id: int) -> list[dict[str, Any]]:
    """Every event of the paper account, as :func:`stored_account` reads them."""
    return stored_account(conn, paper_account_id)[1]


def reconciliar_grupos(groups: Iterable[dict[str, Any]]) -> Resultado:
    return reconciliar(as_stored(group) for group in groups)


def reconciliar_capital(capital: Decimal | None, groups: list[dict[str, Any]]) -> Resultado:
    """The apertura books the capital the paper account was created with (F5E1B-03): a group
    that replays well can still belong to an account of another capital, and then the two
    forms of the equity would start from different amounts."""
    if capital is None:
        return Resultado(False, None, None, "the paper account does not exist")
    if not groups:
        return Resultado(True)
    first = groups[0]
    event_id = first.get("event_id") if isinstance(first, dict) else None
    try:
        request = first["request"]
        if request["event"] != "apertura":
            return Resultado(False, event_id, 0, "the first event is not the apertura")
        booked = from_canonical(request["capital"])
    except (ValueError, KeyError, TypeError) as error:
        return Resultado(False, event_id, 0, f"the apertura cannot be read: {error!r}")
    if booked != capital:
        return Resultado(
            False, event_id, 0, f"the apertura books {booked} and the paper account has {capital}"
        )
    return Resultado(True)


def reconciliar_cuenta(conn: psycopg.Connection, paper_account_id: int) -> Resultado:
    """The reconciliation of §5.8.7 of one paper account, with its capital (F5E1B-03)."""
    capital, groups = stored_account(conn, paper_account_id)
    result = reconciliar_grupos(groups)
    if not result.consistente:
        return result
    return reconciliar_capital(capital, groups)


__all__ = [
    "CAPITAL_SQL",
    "CONFLICT",
    "GROUPS_SQL",
    "NEW_GROUPS_SQL",
    "ConflictoIdempotencia",
    "as_stored",
    "payload",
    "post",
    "reconciliar_capital",
    "reconciliar_cuenta",
    "reconciliar_grupos",
    "stored_account",
    "stored_events",
]
