"""The ledger in PostgreSQL (02 §5.8.6 to §5.8.8; F5-E1b), in the PostgreSQL of the CI.

``ledger.post_event`` books the groups that the pure library gives (``tests/unit/ledger/
escenarios.py``); each test works on paper accounts of its own, because the tables are
insert-only. A refused event must leave nothing: no event, entry, posting, closure or account.
"""

from __future__ import annotations

import copy
import dataclasses
import threading
import uuid
from collections.abc import Callable
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

from kbot.db.roles import LOGIN_ROLES
from kbot.ledger.db import (
    GROUPS_SQL,
    ConflictoIdempotencia,
    as_stored,
    payload,
    post,
    reconciliar_cuenta,
    reconciliar_grupos,
    stored_events,
)
from kbot.ledger.entries import RULES, EventRecord, Template
from kbot.ledger.events import Liberacion, Reserva
from kbot.ledger.reconcile import stored
from tests.unit.ledger.escenarios import SEQUENCES, Libro, day, templates

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
TABLES = ("events", "journal", "postings", "closures", "accounts")


def new_paper(admin: psycopg.Connection) -> int:
    row = admin.execute(
        "INSERT INTO trading.paper_accounts (name, capital) VALUES (%s, 10000)"
        " RETURNING paper_account_id",
        (f"prueba-{uuid.uuid4().hex}",),
    ).fetchone()
    assert row is not None
    return int(row[0])


def counts(admin: psycopg.Connection, paper: int) -> dict[str, int]:
    out = {}
    for table in TABLES:
        row = admin.execute(
            f"SELECT count(*) FROM ledger.{table} WHERE paper_account_id = %s",
            (paper,),
        ).fetchone()
        assert row is not None
        out[table] = int(row[0])
    return out


def book(admin: psycopg.Connection, libro: Libro, upto: int | None = None) -> int:
    """A new paper account with the first ``upto`` events of the book, each one checked."""
    paper = new_paper(admin)
    for record in libro.records[:upto]:
        group = post(admin, paper, record)
        assert as_stored(group) == stored(record, record.request), record.event_id
    return paper


def send(conn: psycopg.Connection, paper: int, data: dict[str, Any]) -> None:
    conn.execute("SELECT ledger.post_event(%s, %s)", (paper, Jsonb(data)))


def refused(admin: psycopg.Connection, paper: int, data: dict[str, Any]) -> None:
    """The event is refused and leaves nothing."""
    before = counts(admin, paper)
    with pytest.raises(psycopg.Error):
        send(admin, paper, data)
    assert counts(admin, paper) == before


def renamed(record: EventRecord, suffix: str) -> dict[str, Any]:
    """The payload of a booked event as a new event: its own id and idempotency key."""
    data = payload(record)
    data["event_id"] = f"{record.event_id}-{suffix}"
    data["dedupe_key"] = f"{record.dedupe_key}-{suffix}"
    return data


def index(libro: Libro, kind: str, entries: int = 1) -> int:
    return next(
        i for i, r in enumerate(libro.records) if r.kind == kind and len(r.entries) >= entries
    )


# Every template, and the reconciliation ------------------------------------------------


def test_every_template_is_booked_and_reconciles(admin: psycopg.Connection) -> None:
    seen: set[Template] = set()
    for name, build in SEQUENCES.items():
        libro = build(f"{name}-{uuid.uuid4().hex[:8]}")
        paper = book(admin, libro)
        result = reconciliar_cuenta(admin, paper)
        assert result.consistente, (name, result)
        assert len(stored_events(admin, paper)) == len(libro.records)
        seen |= templates(libro)
    assert seen == set(Template)


def test_the_rules_of_the_migration_are_those_of_the_library(admin: psycopg.Connection) -> None:
    rows = admin.execute(
        "SELECT template, kind, label, sign, required FROM ledger.template_rules"
    ).fetchall()
    expected = {
        (str(template), str(r.kind), str(r.label), str(r.sign), r.required)
        for template, rules in RULES.items()
        for r in rules
    }
    assert {tuple(row) for row in rows} == expected


# Idempotency and atomicity ---------------------------------------------------------------


def test_the_same_request_gives_its_group_and_another_conflicts(
    admin: psycopg.Connection,
) -> None:
    libro = SEQUENCES["spot"](f"idem-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    before = counts(admin, paper)
    sale = libro.records[index(libro, "venta_spot", 3)]
    again = post(admin, paper, sale)  # a lost answer, asked again
    assert as_stored(again) == stored(sale, sale.request)
    assert counts(admin, paper) == before
    other = dataclasses.replace(sale, request={**sale.request, "price": "61001"})
    with pytest.raises(ConflictoIdempotencia):
        post(admin, paper, other)
    assert counts(admin, paper) == before
    assert reconciliar_cuenta(admin, paper).consistente


def test_a_failure_in_the_middle_of_a_group_leaves_nothing(admin: psycopg.Connection) -> None:
    libro = SEQUENCES["spot"](f"mitad-{uuid.uuid4().hex[:8]}")
    at = index(libro, "venta_spot", 3)
    paper = book(admin, libro, at)
    data = payload(libro.records[at])
    last = data["entries"][-1]["postings"][0]
    last["amount"] = str(D(last["amount"]) + D("0.01"))
    refused(admin, paper, data)
    post(admin, paper, libro.records[at])  # the whole group, afterwards, books
    assert reconciliar_cuenta(admin, paper).consistente


# Each rule refuses its case -------------------------------------------------------------


def opened_with_a_reservation(admin: psycopg.Connection) -> tuple[Libro, int]:
    libro = Libro(f"regla-{uuid.uuid4().hex[:8]}")
    libro.post(Reserva(day(0), libro.key(), "o", "p", D("100")))
    return libro, book(admin, libro)


def corrupt(data: dict[str, Any], change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    out = copy.deepcopy(data)
    change(out)
    return out


def _posting(data: dict[str, Any], kind: str) -> dict[str, Any]:
    return next(p for e in data["entries"] for p in e["postings"] if p["kind"] == kind)


def _amount(kind: str, delta: str) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        item = _posting(data, kind)
        item["amount"] = str(D(item["amount"]) + D(delta))

    return change


def _set(target: str, **values: object) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        _posting(data, target).update(values)

    return change


def _negate(data: dict[str, Any]) -> None:
    for item in data["entries"][0]["postings"]:
        item["amount"] = str(-D(item["amount"]))


def _scale(data: dict[str, Any]) -> None:
    for item in data["entries"][0]["postings"]:
        item["amount"] = str(D(item["amount"]) * 1000)


@pytest.mark.parametrize(
    "change",
    [
        _amount("cash_free", "0.01"),
        _set("cash_reserved", unit="BTC"),
        _set("cash_reserved", kind="fees", order=None),
        _negate,
        _set("cash_free", label=None),
        _set("cash_free", label="residual", label_position=None),
        _scale,
    ],
    ids=[
        "descuadre",
        "otra-unidad",
        "tipo-no-admitido",
        "signo",
        "sin-etiqueta",
        "otra-etiqueta",
        "cash-free-negativo",
    ],
)
def test_each_rule_refuses_a_reservation(
    admin: psycopg.Connection, change: Callable[[dict[str, Any]], None]
) -> None:
    libro, paper = opened_with_a_reservation(admin)
    libro.post(Reserva(day(0), libro.key(), "o2", "p", D("100")))
    refused(admin, paper, corrupt(payload(libro.records[-1]), change))


def test_a_closed_account_a_second_opening_and_a_missing_ordinal(
    admin: psycopg.Connection,
) -> None:
    libro = SEQUENCES["spot"](f"cerrada-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    release = libro.records[-1]  # o2 released and closed
    reservation = libro.records[-2]
    assert (release.kind, reservation.kind) == ("liberacion", "reserva")
    refused(admin, paper, renamed(reservation, "otra-vez"))  # a posting to a closed account
    refused(admin, paper, renamed(libro.records[0], "otra-vez"))  # a second apertura
    sale = libro.records[index(libro, "venta_spot", 3)]
    gap = renamed(sale, "hueco")
    del gap["entries"][1]
    gap["entries"][1]["ordinal"] = 2
    refused(admin, paper, gap)


def test_closing_an_account_that_is_not_zero(admin: psycopg.Connection) -> None:
    libro, paper = opened_with_a_reservation(admin)
    libro.post(Liberacion(day(0), libro.key(), "o", "p", D("100"), True))
    data = payload(libro.records[-1])
    for item in data["entries"][0]["postings"]:
        sign = 1 if D(item["amount"]) > 0 else -1
        item["amount"] = str(D(item["amount"]) - sign * D("0.5"))
    refused(admin, paper, data)


CHANGES = {
    "ledger.events": "UPDATE ledger.events SET event_id = event_id",
    "ledger.journal": "UPDATE ledger.journal SET event_id = event_id",
    "ledger.postings": "UPDATE ledger.postings SET event_id = event_id",
    "ledger.closures": "UPDATE ledger.closures SET event_id = event_id",
    "ledger.accounts": "UPDATE ledger.accounts SET paper_account_id = paper_account_id",
    "trading.paper_accounts": "UPDATE trading.paper_accounts SET name = name",
    "ledger.template_rules": "UPDATE ledger.template_rules SET template = template",
}


@pytest.fixture(scope="module")
def some_rows(connect: Connect) -> None:
    """A booked book with closures, so every table has rows for UPDATE and DELETE."""
    with connect("postgres") as conn:
        book(conn, SEQUENCES["spot"](f"filas-{uuid.uuid4().hex[:8]}"))


@pytest.mark.parametrize("how", ["update", "delete", "truncate"])
@pytest.mark.parametrize("table", sorted(CHANGES))
def test_the_owner_cannot_change_or_remove_a_row(
    admin: psycopg.Connection, some_rows: None, how: str, table: str
) -> None:
    """Insert-only (F5E1-04): the triggers refuse it to the owner itself; TRUNCATE ... CASCADE
    reaches the trigger of every table it would empty."""
    statement = {
        "update": CHANGES[table],
        "delete": f"DELETE FROM {table}",
        "truncate": f"TRUNCATE {table} CASCADE",
    }[how]
    with admin.transaction():
        admin.execute("SET LOCAL ROLE kbot_owner")
        with pytest.raises(errors.RaiseException, match="insert-only"), admin.transaction():
            admin.execute(statement)


# The context (F5E1-06) ------------------------------------------------------------------


def _moved(field: str, kind: str, value: str) -> Callable[[dict[str, Any]], None]:
    def change(data: dict[str, Any]) -> None:
        _posting(data, kind)[field] = value

    return change


def _close_moved(data: dict[str, Any]) -> None:
    for entry in data["entries"]:
        for item in entry["closes"]:
            item["position"] = "otra"


def _relabelled(data: dict[str, Any]) -> None:
    item = _posting(data, "realized_pnl")
    item["label"], item["label_position"] = "residual", None


@pytest.mark.parametrize(
    "change",
    [
        _moved("position", "spot_qty", "otra"),
        _moved("asset", "spot_qty", "ETH"),
        _moved("label_position", "realized_pnl", "otra"),
        _relabelled,
        _close_moved,
    ],
    ids=["posicion", "activo", "etiqueta", "etiqueta-residual", "cierre"],
)
def test_an_injection_out_of_the_context_is_refused(
    admin: psycopg.Connection, change: Callable[[dict[str, Any]], None]
) -> None:
    libro = SEQUENCES["spot"](f"contexto-{uuid.uuid4().hex[:8]}")
    at = index(libro, "venta_spot", 3)  # the sale that leaves dust: venta, comision, traspaso
    paper = book(admin, libro, at)
    refused(admin, paper, corrupt(payload(libro.records[at]), change))
    post(admin, paper, libro.records[at])  # the legitimate sale and its transfer
    assert reconciliar_cuenta(admin, paper).consistente


def test_an_event_of_another_paper_account_is_refused(admin: psycopg.Connection) -> None:
    libro = SEQUENCES["spot"](f"cuenta-{uuid.uuid4().hex[:8]}")
    at = index(libro, "venta_spot")
    book(admin, libro, at)
    other = book(admin, Libro(f"otra-{uuid.uuid4().hex[:8]}"))
    refused(admin, other, payload(libro.records[at]))


# The whole group (F5E1-04, F5E1-14), inserted directly as the owner of the function --------


def as_fn_owner(admin: psycopg.Connection, *statements: tuple[str, tuple[Any, ...]]) -> None:
    """The statements in one transaction as kbot_fn_owner; the commit runs the deferred
    check of the group."""
    with pytest.raises(errors.RaiseException, match="ledger: "), admin.transaction():
        admin.execute("SET LOCAL ROLE kbot_fn_owner")
        for statement, params in statements:
            admin.execute(statement, params)


EVENT = (
    "INSERT INTO ledger.events (event_id, paper_account_id, kind, dedupe_key, request,"
    " request_sha256, position_id, asset, order_id, entry_count)"
    " SELECT %s, paper_account_id, kind, %s, request, request_sha256, position_id, asset,"
    " order_id, entry_count FROM ledger.events WHERE event_id = %s"
)
JOURNAL = (
    "INSERT INTO ledger.journal (event_id, ordinal, paper_account_id, template, position_id,"
    " asset, order_id, event_at, rounding, origin_positions, deficit, incident, posting_count,"
    " closure_count)"
    " SELECT %s, ordinal + %s, paper_account_id, template, position_id, asset, order_id,"
    " event_at, rounding, origin_positions, deficit, incident, posting_count, closure_count"
    " FROM ledger.journal WHERE event_id = %s AND ordinal = %s"
)
POSTINGS = (
    "INSERT INTO ledger.postings (event_id, ordinal, line, ledger_account_id,"
    " paper_account_id, unit, amount, label, label_position_id)"
    " SELECT %s, ordinal + %s, line + %s, ledger_account_id, paper_account_id, unit, amount,"
    " label, label_position_id FROM ledger.postings WHERE event_id = %s AND ordinal = %s"
)
CLOSURE = (
    "INSERT INTO ledger.closures (ledger_account_id, event_id, ordinal, line, paper_account_id)"
    " SELECT a.ledger_account_id, e.event_id, 0, 0, e.paper_account_id"
    " FROM ledger.events e JOIN ledger.accounts a USING (paper_account_id)"
    " WHERE e.event_id = %s AND NOT EXISTS"
    " (SELECT 1 FROM ledger.closures c WHERE c.ledger_account_id = a.ledger_account_id)"
    " ORDER BY a.ledger_account_id LIMIT 1"
)


def test_only_a_whole_group_commits(admin: psycopg.Connection) -> None:
    libro, paper = opened_with_a_reservation(admin)
    source = libro.records[-1].event_id  # a reservation: one entry with two postings
    before = counts(admin, paper)
    new = f"{source}-copia"
    as_fn_owner(admin, (EVENT, (new, "solo-evento", source)))
    as_fn_owner(
        admin,
        (EVENT, (new, "sin-apuntes", source)),
        (JOURNAL, (new, 0, source, 0)),
    )
    as_fn_owner(
        admin,
        (EVENT, (new, "medio", source)),
        (JOURNAL, (new, 0, source, 0)),
        (POSTINGS + " AND line = 0", (new, 0, 0, source, 0)),
    )
    # an entry, postings or a closure added to an event already committed
    as_fn_owner(admin, (JOURNAL, (source, 1, source, 0)), (POSTINGS, (source, 1, 0, source, 0)))
    as_fn_owner(admin, (POSTINGS, (source, 0, 10, source, 0)))
    as_fn_owner(admin, (CLOSURE, (source,)))
    assert counts(admin, paper) == before
    assert reconciliar_cuenta(admin, paper).consistente


# Concurrency -------------------------------------------------------------------------------


def test_two_transactions_on_one_account_are_ordered_by_the_lock(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """Each reservation of 6,000 fits alone, not both: the second waits for the lock of the
    paper account and then sees the first, so it is refused and cash_free stays 4,000."""
    first = Libro(f"concurrencia-a-{uuid.uuid4().hex[:8]}")
    second = Libro(f"concurrencia-b-{uuid.uuid4().hex[:8]}")
    paper = book(admin, first)
    first.post(Reserva(day(0), first.key(), "o1", "p1", D("6000")))
    second.post(Reserva(day(0), second.key(), "o2", "p2", D("6000")))
    other_data = payload(second.records[-1])
    other_data["dedupe_key"] = f"{other_data['dedupe_key']}-b"
    holder = connect("postgres", autocommit=False)
    outcome: list[BaseException | None] = []

    def other() -> None:
        with connect("postgres") as conn:
            try:
                send(conn, paper, other_data)
                outcome.append(None)
            except psycopg.Error as error:
                outcome.append(error)

    try:
        send(holder, paper, payload(first.records[-1]))  # holds the lock of the paper account
        thread = threading.Thread(target=other)
        thread.start()
        thread.join(1)
        assert thread.is_alive(), "the second event did not wait for the lock"
        holder.commit()
        thread.join(30)
    finally:
        holder.close()
    assert len(outcome) == 1 and isinstance(outcome[0], psycopg.Error), outcome
    row = admin.execute(
        "SELECT sum(p.amount) FROM ledger.postings p"
        " JOIN ledger.accounts a USING (ledger_account_id)"
        " WHERE p.paper_account_id = %s AND a.kind = 'cash_free'",
        (paper,),
    ).fetchone()
    assert row is not None and row[0] == D("4000")
    assert reconciliar_cuenta(admin, paper).consistente


# Reconciliation of a corruption ----------------------------------------------------------


def test_the_reconciliation_finds_a_corrupted_posting(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """A posting altered by the superuser with the triggers off, as a corruption would: the
    reconciliation names its event and ordinal. Rolled back, so no other test sees it."""
    libro = SEQUENCES["futuros"](f"corrupta-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    target = libro.records[-1]
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        conn.execute(
            "UPDATE ledger.postings SET amount = amount + 1"
            " WHERE event_id = %s AND ordinal = 0 AND line = 0",
            (target.event_id,),
        )
        rows = conn.execute(GROUPS_SQL, (paper,)).fetchall()
        result = reconciliar_grupos(row[0] for row in rows)
        conn.rollback()
    assert (result.consistente, result.event_id, result.ordinal) == (False, target.event_id, 0)
    assert reconciliar_cuenta(admin, paper).consistente


# Privileges (F5E1-07) ----------------------------------------------------------------------


@pytest.mark.parametrize("role", sorted(LOGIN_ROLES))
def test_no_service_can_post_or_write_the_ledger(connect: Connect, role: str) -> None:
    with connect(role) as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("SELECT ledger.post_event(1, '{}'::jsonb)")
        for table in TABLES:
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(f"DELETE FROM ledger.{table}")
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("INSERT INTO trading.paper_accounts (name, capital) VALUES ('x', 1)")
