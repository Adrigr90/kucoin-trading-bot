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

from kbot.db.roles import LOGIN_ROLES, connect_roles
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

# The rules of these tests (F5E1B-04). Every check that a mutant of tools/mutantes_ledger_db.py
# can make fail says its rule, as "Bn | what failed", so the tool classifies a failure by the
# rule it broke, never by the name of the test that failed:
#   B1 the idempotency of the event;
#   B2 the whole group: nothing commits but a whole group, nothing is annexed later;
#   B3 the isolation and the lock of the writer (§8, F5E1B-01);
#   B4 one apertura per paper account (F5E1B-02);
#   B5 the capital of the paper account in its apertura (F5E1B-03);
#   B6 the other rules of the base: templates, context, closed accounts, balances.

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


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


def refused(admin: psycopg.Connection, paper: int, data: dict[str, Any], rule: str) -> None:
    """The event is refused and leaves nothing."""
    before = counts(admin, paper)
    try:
        send(admin, paper, data)
    except psycopg.Error:
        pass
    else:
        raise AssertionError(f"{rule} | {data.get('event_id')} was booked")
    check(rule, counts(admin, paper) == before, f"the refused {data.get('event_id')} left rows")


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
    check("B1", as_stored(again) == stored(sale, sale.request), "the retry gave another group")
    check("B1", counts(admin, paper) == before, "the retry added rows")
    other = dataclasses.replace(sale, request={**sale.request, "price": "61001"})
    try:
        post(admin, paper, other)
    except ConflictoIdempotencia:
        pass
    else:
        raise AssertionError("B1 | another request with the same key was booked")
    check("B1", counts(admin, paper) == before, "the conflict added rows")
    check("B1", reconciliar_cuenta(admin, paper).consistente, "the account does not reconcile")


def test_a_failure_in_the_middle_of_a_group_leaves_nothing(admin: psycopg.Connection) -> None:
    libro = SEQUENCES["spot"](f"mitad-{uuid.uuid4().hex[:8]}")
    at = index(libro, "venta_spot", 3)
    paper = book(admin, libro, at)
    data = payload(libro.records[at])
    last = data["entries"][-1]["postings"][0]
    last["amount"] = str(D(last["amount"]) + D("0.01"))
    refused(admin, paper, data, "B2")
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
    refused(admin, paper, corrupt(payload(libro.records[-1]), change), "B6")


def test_a_closed_account_a_second_opening_and_a_missing_ordinal(
    admin: psycopg.Connection,
) -> None:
    libro = SEQUENCES["spot"](f"cerrada-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    release = libro.records[-1]  # o2 released and closed
    reservation = libro.records[-2]
    assert (release.kind, reservation.kind) == ("liberacion", "reserva")
    refused(admin, paper, renamed(reservation, "otra-vez"), "B6")  # a posting to a closed account
    refused(admin, paper, renamed(libro.records[0], "otra-vez"), "B4")  # a second apertura
    sale = libro.records[index(libro, "venta_spot", 3)]
    gap = renamed(sale, "hueco")
    del gap["entries"][1]
    gap["entries"][1]["ordinal"] = 2
    refused(admin, paper, gap, "B2")


def test_closing_an_account_that_is_not_zero(admin: psycopg.Connection) -> None:
    libro, paper = opened_with_a_reservation(admin)
    libro.post(Liberacion(day(0), libro.key(), "o", "p", D("100"), True))
    data = payload(libro.records[-1])
    for item in data["entries"][0]["postings"]:
        sign = 1 if D(item["amount"]) > 0 else -1
        item["amount"] = str(D(item["amount"]) - sign * D("0.5"))
    refused(admin, paper, data, "B6")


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
    refused(admin, paper, corrupt(payload(libro.records[at]), change), "B6")
    post(admin, paper, libro.records[at])  # the legitimate sale and its transfer
    assert reconciliar_cuenta(admin, paper).consistente


def test_an_event_of_another_paper_account_is_refused(admin: psycopg.Connection) -> None:
    libro = SEQUENCES["spot"](f"cuenta-{uuid.uuid4().hex[:8]}")
    at = index(libro, "venta_spot")
    book(admin, libro, at)
    other = book(admin, Libro(f"otra-{uuid.uuid4().hex[:8]}"))
    refused(admin, other, payload(libro.records[at]), "B6")


# The whole group (F5E1-04, F5E1-14), inserted directly as the owner of the function --------


def as_fn_owner(
    admin: psycopg.Connection,
    *statements: tuple[str, tuple[Any, ...]],
    rule: str = "B2",
    error: type[psycopg.Error] = errors.RaiseException,
) -> None:
    """The statements in one transaction as kbot_fn_owner, which must not commit: the commit
    runs the deferred check of the group, which refuses them (or ``error`` refuses them
    before)."""
    try:
        with admin.transaction():
            admin.execute("SET LOCAL ROLE kbot_fn_owner")
            for statement, params in statements:
                admin.execute(statement, params)
    except error as refusal:
        if isinstance(refusal, errors.RaiseException):
            message = refusal.diag.message_primary or ""
            check(rule, message.startswith("ledger: "), f"refused by another check: {message}")
        return
    raise AssertionError(f"{rule} | the statements as kbot_fn_owner committed")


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
JOURNAL_AT = (  # with its own entry_seq (F5E1B-02)
    "INSERT INTO ledger.journal (event_id, ordinal, entry_seq, paper_account_id, template,"
    " position_id, asset, order_id, event_at, rounding, origin_positions, deficit, incident,"
    " posting_count, closure_count)"
    " SELECT %s, ordinal + %s, %s, paper_account_id, template, position_id, asset, order_id,"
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


def cash_free(admin: psycopg.Connection, paper: int) -> D:
    row = admin.execute(
        "SELECT sum(p.amount) FROM ledger.postings p"
        " JOIN ledger.accounts a USING (ledger_account_id)"
        " WHERE p.paper_account_id = %s AND a.kind = 'cash_free'",
        (paper,),
    ).fetchone()
    assert row is not None
    return D(row[0])


def test_two_transactions_on_one_account_are_ordered_by_the_lock(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """Each reservation of 6,000 fits alone, not both: the second waits for the lock of the
    paper account and then sees the first, so it is refused and cash_free stays 4,000. The
    retry that waited for the lock, of the request the holder booked, gives its group."""
    first = Libro(f"concurrencia-a-{uuid.uuid4().hex[:8]}")
    second = Libro(f"concurrencia-b-{uuid.uuid4().hex[:8]}")
    paper = book(admin, first)
    first.post(Reserva(day(0), first.key(), "o1", "p1", D("6000")))
    second.post(Reserva(day(0), second.key(), "o2", "p2", D("6000")))
    other_data = payload(second.records[-1])
    other_data["dedupe_key"] = f"{other_data['dedupe_key']}-b"
    holder = connect("postgres", autocommit=False)
    outcome: list[BaseException | None] = []
    retried: list[dict[str, Any] | BaseException] = []

    def other() -> None:
        with connect("postgres") as conn:
            try:
                send(conn, paper, other_data)
                outcome.append(None)
            except psycopg.Error as error:
                outcome.append(error)

    def again() -> None:
        with connect("postgres") as conn:
            try:
                retried.append(post(conn, paper, first.records[-1]))
            except psycopg.Error as error:
                retried.append(error)

    try:
        send(holder, paper, payload(first.records[-1]))  # holds the lock of the paper account
        threads = [threading.Thread(target=other), threading.Thread(target=again)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(1)
        check("B3", all(t.is_alive() for t in threads), "a writer did not wait for the lock")
        holder.commit()
        for thread in threads:
            thread.join(30)
    finally:
        holder.close()
    check(
        "B3",
        len(outcome) == 1 and isinstance(outcome[0], psycopg.Error),
        f"the second reservation fitted: {outcome}",
    )
    booked = stored(first.records[-1], first.records[-1].request)
    check(
        "B3",
        len(retried) == 1 and isinstance(retried[0], dict) and as_stored(retried[0]) == booked,
        f"the retry after the lock did not give the booked group: {retried}",
    )
    check("B3", cash_free(admin, paper) == D("4000"), f"cash_free {cash_free(admin, paper)}")
    check("B3", reconciliar_cuenta(admin, paper).consistente, "the account does not reconcile")


@pytest.mark.parametrize(
    "isolation", [psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE]
)
def test_the_writer_refuses_a_snapshot_older_than_the_lock(
    admin: psycopg.Connection, connect: Connect, isolation: psycopg.IsolationLevel
) -> None:
    """F5E1B-01: the locked row is never updated, so a writer whose snapshot is older than
    the reservation of another would not see it after the lock, and both reservations of
    6,000 would fit. The writer runs only in READ COMMITTED: the stale one is refused before
    it writes, and cash_free stays 4,000."""
    first = Libro(f"aislamiento-a-{uuid.uuid4().hex[:8]}")
    second = Libro(f"aislamiento-b-{uuid.uuid4().hex[:8]}")
    paper = book(admin, first)
    first.post(Reserva(day(0), first.key(), "o1", "p1", D("6000")))
    second.post(Reserva(day(0), second.key(), "o2", "p2", D("6000")))
    late = payload(second.records[-1])
    late["dedupe_key"] = f"{late['dedupe_key']}-b"
    stale = connect("postgres", autocommit=False)
    stale.isolation_level = isolation
    stale.execute(  # its snapshot, taken before the first reservation
        "SELECT count(*) FROM ledger.postings WHERE paper_account_id = %s", (paper,)
    )
    holder = connect("postgres", autocommit=False)
    outcome: list[BaseException | None] = []

    def late_writer() -> None:
        try:
            send(stale, paper, late)
            stale.commit()
            outcome.append(None)
        except psycopg.Error as error:
            stale.rollback()
            outcome.append(error)

    try:
        send(holder, paper, payload(first.records[-1]))  # holds the lock of the paper account
        thread = threading.Thread(target=late_writer)
        thread.start()
        thread.join(1)
        holder.commit()
        thread.join(30)
    finally:
        holder.close()
        stale.close()
    refusal = outcome[0] if len(outcome) == 1 else None
    check(
        "B3",
        isinstance(refusal, errors.RaiseException)
        and refusal.diag.message_primary == "ledger.post_event: only in READ COMMITTED",
        f"the writer in {isolation.name} was not refused: {outcome}",
    )
    check("B3", cash_free(admin, paper) == D("4000"), f"cash_free {cash_free(admin, paper)}")
    check("B3", reconciliar_cuenta(admin, paper).consistente, "the account does not reconcile")


# One apertura, with the capital of its paper account (F5E1B-02, F5E1B-03) ------------------


def test_a_second_apertura_never_commits_whatever_its_entry_seq(
    admin: psycopg.Connection,
) -> None:
    """F5E1B-02: entry_seq is GENERATED BY DEFAULT, so an insert may bring its own. A second
    apertura with a lower, the same or a higher one never commits; the retry of the first
    gives its group."""
    libro = Libro(f"apertura-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    source = libro.records[0].event_id
    row = admin.execute(
        "SELECT entry_seq FROM ledger.journal WHERE event_id = %s", (source,)
    ).fetchone()
    bounds = admin.execute("SELECT min(entry_seq), max(entry_seq) FROM ledger.journal").fetchone()
    assert row is not None and bounds is not None
    seq, (lowest, highest) = row[0], bounds
    before = counts(admin, paper)
    cases = (
        ("menor", lowest - 1, errors.RaiseException),
        ("igual", seq, errors.UniqueViolation),
        ("mayor", highest + 1, errors.RaiseException),
    )
    for name, entry_seq, error in cases:
        new = f"{source}-{name}"
        as_fn_owner(
            admin,
            (EVENT, (new, f"apertura-{name}", source)),
            (JOURNAL_AT, (new, 0, entry_seq, source, 0)),
            (POSTINGS, (new, 0, 0, source, 0)),
            rule="B4",
            error=error,
        )
    check("B4", counts(admin, paper) == before, "a second apertura left rows")
    again = post(admin, paper, libro.records[0])
    booked = stored(libro.records[0], libro.records[0].request)
    check("B4", as_stored(again) == booked, "the retry of the apertura gave another group")
    check("B4", counts(admin, paper) == before, "the retry of the apertura added rows")


def test_the_apertura_books_the_capital_of_its_paper_account(admin: psycopg.Connection) -> None:
    """F5E1B-03: a paper account of 10,000 refuses an apertura of 5,000 or of 10,001; the one
    of 10,000 books, and its retry gives its group."""
    paper = new_paper(admin)
    for capital in ("5000", "10001"):
        wrong = Libro(f"capital-{capital}-{uuid.uuid4().hex[:8]}", D(capital))
        refused(admin, paper, payload(wrong.records[0]), "B5")
    right = Libro(f"capital-10000-{uuid.uuid4().hex[:8]}")
    group = post(admin, paper, right.records[0])
    booked = stored(right.records[0], right.records[0].request)
    check("B5", as_stored(group) == booked, "the apertura of the capital was not booked")
    before = counts(admin, paper)
    check("B5", as_stored(post(admin, paper, right.records[0])) == booked, "the retry differs")
    check("B5", counts(admin, paper) == before, "the retry of the apertura added rows")
    check("B5", reconciliar_cuenta(admin, paper).consistente, "the account does not reconcile")


def test_the_reconciliation_finds_a_capital_that_is_not_the_apertura(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """F5E1B-03: the capital of a paper account changed by the superuser with the triggers
    off, as a corruption would, makes the reconciliation of that account inconsistent at its
    apertura; it is put back afterwards, so no other test sees it."""
    libro = Libro(f"capital-cambiado-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)

    def shift(delta: int) -> None:
        with connect("postgres", autocommit=False) as conn:
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute(
                "UPDATE trading.paper_accounts SET capital = capital + %s"
                " WHERE paper_account_id = %s",
                (delta, paper),
            )

    shift(1)
    try:
        result = reconciliar_cuenta(admin, paper)
    finally:
        shift(-1)
    check(
        "B5",
        (result.consistente, result.event_id, result.ordinal)
        == (False, libro.records[0].event_id, 0),
        f"a capital of 10,001 with an apertura of 10,000 reconciles: {result}",
    )
    check("B5", reconciliar_cuenta(admin, paper).consistente, "the account does not reconcile")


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
    if role not in connect_roles():  # in Kraken's base it does not even get in
        with pytest.raises(psycopg.OperationalError, match="CONNECT"):
            connect(role)
        return
    with connect(role) as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("SELECT ledger.post_event(1, '{}'::jsonb)")
        for table in TABLES:
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(f"DELETE FROM ledger.{table}")
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("INSERT INTO trading.paper_accounts (name, capital) VALUES ('x', 1)")
