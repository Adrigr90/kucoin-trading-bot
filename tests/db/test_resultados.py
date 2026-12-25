"""The results of the simulator in PostgreSQL (02 §7.2.9; F5-E2b), in the PostgreSQL of the CI.

The five functions of migration 0007 run as the administrator here: nobody has EXECUTE in
F5-E2. The classifications come from the library (``kbot.sim.clasificador``), so the database
recomputes what the library computes. Each test works on paper accounts of its own.
"""

from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.core import jcs
from kbot.db.roles import LOGIN_ROLES
from kbot.ledger.db import payload
from kbot.ledger.entries import EventRecord
from kbot.ledger.events import CierrePolvo, CompraSpot, Correccion, Reserva
from kbot.sim.clasificador import Clasificacion, Criterio, Criterios, Rama, clasificar
from tests.db.test_ledger import book, counts, new_paper
from tests.unit.ledger.escenarios import SEQUENCES, Libro, day, fee

pytestmark = pytest.mark.db

# The rules of these tests, as "Rn | what failed":
#   R1 the idempotency of the record, the evidence and the classification;
#   R2 the owner of each event: one result, of its position (F5E2-15);
#   R3 the chain of the evidence;
#   R4 the classification: precedence, range, what is retained, the order of seq;
#   R5 the correction: one transition, its base, its request, its link (§7.2.8);
#   R6 the lock, the isolation and all or nothing;
#   R7 insert-only, and only svc-broker executes three of the functions (§7.5.11).

Connect = Callable[..., psycopg.Connection]
CONFLICT = "conflicto_idempotencia"
FUNCTIONS = (
    "trading.record_result(bigint,jsonb)",
    "trading.link_events(bigint,uuid,text[])",
    "trading.add_evidence(bigint,uuid,integer,text,text,timestamp with time zone)",
    "trading.classify_result(bigint,uuid,integer,jsonb)",
    "trading.apply_correction(bigint,uuid,integer,integer,jsonb,jsonb)",
)
# svc-broker says what is known of a result, what it is worth and its corrections; the other two
# are called by the functions of 0009 (§7.5.11).
BROKER_EXECUTES = FUNCTIONS[2:]
TABLES = ("sim_results", "sim_evidence", "sim_result_events", "sim_classifications")
UNTIL = datetime(2026, 12, 1, 12, tzinfo=UTC)
FINAL = Criterios(Criterio.CUMPLE, Criterio.CUMPLE, Criterio.NO_APLICA, Criterio.CUMPLE)
PARTIAL = Criterios(Criterio.PARCIAL, Criterio.CUMPLE, Criterio.NO_APLICA, Criterio.CUMPLE)


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


def call(conn: psycopg.Connection, sql: str, *args: Any) -> Any:
    row = conn.execute(sql, args).fetchone()
    assert row is not None
    return row[0]


def refused(
    rule: str, what: str, run: Callable[[], Any], conflict: bool = False, because: str = ""
) -> None:
    """``run`` fails; with ``conflict``, with conflicto_idempotencia; with ``because``, by
    the check of the function that says it, not by another one of the database."""
    try:
        run()
    except psycopg.Error as error:
        primary = error.diag.message_primary or ""
        check(rule, not conflict or primary == CONFLICT, f"{what}: {primary}")
        check(rule, because in primary, f"{what}: refused otherwise: {primary}")
        return
    raise AssertionError(f"{rule} | {what}: accepted")


def accepted(rule: str, what: str, run: Callable[[], Any]) -> Any:
    """``run`` succeeds: a refusal of the database is a failure of ``rule``."""
    try:
        return run()
    except psycopg.Error as error:
        raise AssertionError(f"{rule} | {what}: refused: {error.diag.message_primary}") from error


def request(
    result: uuid.UUID, position: str | None = "p", asset: str | None = None, market: str = "spot"
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "result_id": str(result),
        "class": "posicion" if position is not None else "residual",
        "market": market,
    }
    if position is not None:
        data["position"] = position
    if asset is not None:
        data["asset"] = asset
    return {"request": data, "request_sha256": hashlib.sha256(jcs.canonicalize(data)).hexdigest()}


def record(conn: psycopg.Connection, paper: int, data: dict[str, Any]) -> Any:
    return call(conn, "SELECT trading.record_result(%s, %s)", paper, Jsonb(data))


def new_result(conn: psycopg.Connection, paper: int, position: str = "p") -> uuid.UUID:
    result = uuid.uuid4()
    record(conn, paper, request(result, position))
    return result


def link(conn: psycopg.Connection, paper: int, result: uuid.UUID, events: list[str]) -> int:
    return int(call(conn, "SELECT trading.link_events(%s, %s, %s)", paper, result, events))


def evidence_text(revision: int, note: str = "") -> str:
    return json.dumps({"revision": revision, "note": note}, separators=(",", ":"))


def add_evidence(
    conn: psycopg.Connection,
    paper: int,
    result: uuid.UUID,
    revision: int,
    text: str | None = None,
    until: datetime | None = None,
    sha256: str | None = None,
) -> Any:
    text = evidence_text(revision) if text is None else text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest() if sha256 is None else sha256
    until = UNTIL + timedelta(minutes=revision) if until is None else until
    return call(
        conn,
        "SELECT trading.add_evidence(%s, %s, %s, %s, %s, %s)",
        paper,
        result,
        revision,
        text,
        digest,
        until,
    )


def sha_of(revision: int) -> str:
    return hashlib.sha256(evidence_text(revision).encode("utf-8")).hexdigest()


def as_json(c: Clasificacion, revision: int) -> dict[str, Any]:
    def branch(rama: Rama) -> dict[str, str]:
        return {"id": rama.rama_id, "res": str(rama.res)}

    return {
        "evidence_sha256": sha_of(revision),
        "f1": str(c.criterios.f1),
        "f2v": str(c.criterios.f2v),
        "f2m": str(c.criterios.f2m),
        "f3": str(c.criterios.f3),
        "state": str(c.estado),
        "range": None if c.rango is None else [str(c.rango[0]), str(c.rango[1])],
        "branch": branch(c.rama),
        "retained_state": str(c.estado_retenido),
        "retained_worst": None if c.peor_retenido is None else str(c.peor_retenido),
        "retained_branch": branch(c.rama_retenida),
        "classifier_version": "f5e2a",
    }


def classify(conn: psycopg.Connection, paper: int, result: uuid.UUID, revision: int, c: Any) -> Any:
    return call(
        conn, "SELECT trading.classify_result(%s, %s, %s, %s)", paper, result, revision, Jsonb(c)
    )


def position_book(prefix: str) -> Libro:
    """A Spot position bought and closed to dust: reserva, compra_spot and cierre_polvo."""
    r = Libro(prefix)
    r.post(Reserva(day(0), r.key(), "o1", "p", D("600")))
    r.post(
        CompraSpot(
            day(0), r.key(), "o1", "p", "BTC", D("0.01"), D("60000"), fee("0.00001", "BTC"), True
        )
    )
    r.post(CierrePolvo(day(0, 1), r.key(), "p", "BTC", D("60000")))
    return r


def correction(r: Libro, result: uuid.UUID, revision: int, base: int, amount: str) -> EventRecord:
    return r.post(
        Correccion(
            day(0, 2), r.key(), "p", str(result), revision, base, D(amount), D(0), D(0), D(0)
        )
    )


def correct(
    conn: psycopg.Connection,
    paper: int,
    result: uuid.UUID,
    revision: int,
    base: int,
    event: dict[str, Any],
    c: dict[str, Any] | None = None,
) -> Any:
    return call(
        conn,
        "SELECT trading.apply_correction(%s, %s, %s, %s, %s, %s)",
        paper,
        result,
        revision,
        base,
        Jsonb(event),
        None if c is None else Jsonb(c),
    )


def rows(admin: psycopg.Connection, table: str, result: uuid.UUID) -> int:
    return int(call(admin, f"SELECT count(*) FROM trading.{table} WHERE result_id = %s", result))


def booked_position(admin: psycopg.Connection) -> tuple[Libro, int, uuid.UUID]:
    """The position booked, its result recorded and linked, with the revision 1 classified."""
    libro = position_book(f"resultado-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    result = new_result(admin, paper)
    events = [r.event_id for r in libro.records if r.kind != "apertura"]
    link(admin, paper, result, events)
    add_evidence(admin, paper, result, 1)
    first = clasificar(1, FINAL, None, Rama("b1", D("-11")), None)
    classify(admin, paper, result, 1, as_json(first, 1))
    return libro, paper, result


# The record ------------------------------------------------------------------------------


def test_a_result_is_recorded_once_per_position(admin: psycopg.Connection) -> None:
    paper = new_paper(admin)
    result = uuid.uuid4()
    data = request(result)
    record(admin, paper, data)
    record(admin, paper, data)
    check("R1", rows(admin, "sim_results", result) == 1, "the retry recorded it twice")
    other = request(result, market="futures")
    refused("R1", "the same UUID with another request", lambda: record(admin, paper, other), True)
    refused(
        "R1",
        "another UUID for the same position",
        lambda: record(admin, paper, request(uuid.uuid4())),
        True,
    )
    refused(
        "R1",
        "the same UUID in another paper account",
        lambda: record(admin, new_paper(admin), data),
        True,
    )
    refused(
        "R1",
        "a residual result of Futures",
        lambda: record(admin, paper, request(uuid.uuid4(), None, "BTC", "futures")),
    )


def test_two_sessions_record_the_same_result_once(
    admin: psycopg.Connection, connect: Connect
) -> None:
    paper = new_paper(admin)
    result = uuid.uuid4()
    data = request(result)
    holder = connect("postgres", autocommit=False)
    outcome: list[Any] = []

    def again() -> None:
        with connect("postgres") as conn:
            try:
                outcome.append(record(conn, paper, data))
            except psycopg.Error as error:
                outcome.append(error)

    try:
        record(holder, paper, data)
        thread = threading.Thread(target=again)
        thread.start()
        thread.join(1)
        check("R6", thread.is_alive(), "the second session did not wait for the lock")
        holder.commit()
        thread.join(30)
    finally:
        holder.close()
    check("R6", len(outcome) == 1 and isinstance(outcome[0], dict), f"the retry: {outcome}")
    check("R6", rows(admin, "sim_results", result) == 1, "two sessions recorded it twice")


def test_only_in_read_committed(connect: Connect) -> None:
    with connect("postgres", autocommit=False) as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        paper = new_paper(conn)
        refused("R6", "REPEATABLE READ", lambda: record(conn, paper, request(uuid.uuid4())))
        conn.rollback()


def test_the_record_and_its_first_classification_are_whole(connect: Connect) -> None:
    result = uuid.uuid4()
    with connect("postgres", autocommit=False) as conn:
        paper = new_paper(conn)
        conn.commit()
        record(conn, paper, request(result))
        add_evidence(conn, paper, result, 1)
        bad = as_json(clasificar(1, FINAL, None, Rama("b1", D("-11")), None), 1)
        bad["state"] = "acotada"
        refused(
            "R6",
            "a classification against the precedence",
            lambda: classify(conn, paper, result, 1, bad),
        )
        conn.rollback()
    with connect("postgres") as admin:
        check("R6", rows(admin, "sim_results", result) == 0, "the record outlived its failure")


# The owner of each event -----------------------------------------------------------------


def test_each_event_has_one_result_of_its_position(admin: psycopg.Connection) -> None:
    libro = position_book(f"dueno-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    events = [r.event_id for r in libro.records if r.kind != "apertura"]
    result = new_result(admin, paper)
    check("R2", link(admin, paper, result, events) == 3, "the three events of the position")
    check("R2", link(admin, paper, result, events) == 0, "linking again does nothing")
    other = new_result(admin, paper, "q")
    refused("R2", "an event of another position", lambda: link(admin, paper, other, events[:1]))
    apertura = libro.records[0].event_id
    refused("R2", "the apertura of the account", lambda: link(admin, paper, result, [apertura]))
    elsewhere = book(admin, position_book(f"otra-{uuid.uuid4().hex[:8]}"))
    foreign = new_result(admin, elsewhere)
    refused("R2", "an event of another account", lambda: link(admin, elsewhere, foreign, events))
    refused(
        "R2",
        "a result of another account",
        lambda: link(admin, paper, foreign, events),
    )
    owners = call(
        admin,
        "SELECT count(DISTINCT result_id) FROM trading.sim_result_events WHERE event_id = ANY(%s)",
        events,
    )
    check("R2", owners == 1, f"the events have {owners} owners")


def test_a_residual_result_owns_only_the_dust_sales_of_its_asset(admin: psycopg.Connection) -> None:
    libro = SEQUENCES["spot"](f"residual-{uuid.uuid4().hex[:8]}")
    paper = book(admin, libro)
    sales = [r.event_id for r in libro.records if r.kind == "venta_polvo"]
    others = [r.event_id for r in libro.records if r.kind == "compra_spot"]
    result = uuid.uuid4()
    record(admin, paper, request(result, None, "BTC"))
    check("R2", link(admin, paper, result, sales) == len(sales) > 0, "its dust sales")
    refused("R2", "an event of a position", lambda: link(admin, paper, result, others))
    refused(
        "R2",
        "a second residual result of the asset",
        lambda: record(admin, paper, request(uuid.uuid4(), None, "BTC")),
        True,
    )


# The evidence ----------------------------------------------------------------------------


def test_the_evidence_is_a_chain_of_revisions(admin: psycopg.Connection) -> None:
    paper = new_paper(admin)
    result = new_result(admin, paper)
    refused(
        "R3",
        "the revision 2 before the 1",
        lambda: add_evidence(admin, paper, result, 2),
        because="is not the next one",
    )
    add_evidence(admin, paper, result, 1)
    add_evidence(admin, paper, result, 1)
    check("R1", rows(admin, "sim_evidence", result) == 1, "the retry added it twice")
    refused(
        "R1",
        "the revision 1 with other evidence",
        lambda: add_evidence(admin, paper, result, 1, evidence_text(1, "otra")),
        True,
    )
    refused(
        "R3",
        "a hash that is not that of the bytes",
        lambda: add_evidence(admin, paper, result, 2, sha256="0" * 64),
    )
    refused(
        "R3",
        "the revision 3 after the 1",
        lambda: add_evidence(admin, paper, result, 3),
        because="is not the next one",
    )
    refused(
        "R3",
        "a revision that ends before the previous one",
        lambda: add_evidence(admin, paper, result, 2, until=UNTIL),
    )
    add_evidence(admin, paper, result, 2, until=UNTIL + timedelta(minutes=1))  # the same hour
    previous = call(
        admin,
        "SELECT previous FROM trading.sim_evidence WHERE result_id = %s AND revision = 2",
        result,
    )
    check("R3", previous == 1, f"the revision 2 points to {previous}")


# The classification ----------------------------------------------------------------------


def test_the_classifications_are_ordered_by_seq_and_never_improve(
    admin: psycopg.Connection,
) -> None:
    paper = new_paper(admin)
    result = new_result(admin, paper)
    for revision in (1, 2, 3, 4):
        add_evidence(admin, paper, result, revision)
    first = clasificar(1, PARTIAL, (D("20"), D("-11")), Rama("b2", D("-11")), None)
    done = accepted("R4", "the first", lambda: classify(admin, paper, result, 1, as_json(first, 1)))
    check("R4", done["seq"] == 1, "seq 1")
    again = accepted(
        "R1", "the retry", lambda: classify(admin, paper, result, 1, as_json(first, 1))
    )
    check("R1", again["seq"] == 1 and rows(admin, "sim_classifications", result) == 1, "retry")
    # A better branch is admitted as evidence; what is retained keeps the worst.
    second = clasificar(2, FINAL, None, Rama("b1", D("20")), first)
    done = accepted(
        "R4", "the second", lambda: classify(admin, paper, result, 2, as_json(second, 2))
    )
    check("R4", done["seq"] == 2, "seq 2")
    retained = admin.execute(
        "SELECT retained_state, retained_worst, retained_branch_id FROM trading.sim_classifications"
        " WHERE result_id = %s AND seq = 2",
        (result,),
    ).fetchone()
    check("R4", retained == ("acotada", D("-11"), "b2"), f"what is retained: {retained}")
    other = as_json(second, 2)
    other["classifier_version"] = "otra"
    refused(
        "R1",
        "the revision 2 classified otherwise",
        lambda: classify(admin, paper, result, 2, other),
        True,
    )

    third = clasificar(3, FINAL, None, Rama("b1", D("20")), second)
    improves = as_json(third, 3)
    improves["retained_state"] = "final_modelo"
    refused(
        "R4", "a retained state that improves", lambda: classify(admin, paper, result, 3, improves)
    )
    improves = as_json(third, 3)
    improves["retained_branch"] = {"id": "b1", "res": "20"}
    refused(
        "R4", "a settled branch that improves", lambda: classify(admin, paper, result, 3, improves)
    )
    improves = as_json(third, 3)
    improves["retained_worst"] = "-5"
    refused(
        "R4", "a worst extreme that improves", lambda: classify(admin, paper, result, 3, improves)
    )
    against = as_json(third, 3)
    against["state"] = "no_verificable"
    refused(
        "R4", "a state against the precedence", lambda: classify(admin, paper, result, 3, against)
    )
    bare = as_json(clasificar(3, PARTIAL, (D("1"), D("-1")), Rama("b3", D("-1")), second), 3)
    bare["range"] = None
    refused("R4", "acotada without its range", lambda: classify(admin, paper, result, 3, bare))
    wrong = as_json(third, 3)
    wrong["evidence_sha256"] = sha_of(4)
    refused("R4", "the hash of another revision", lambda: classify(admin, paper, result, 3, wrong))

    fourth = clasificar(4, FINAL, None, Rama("b1", D("20")), second)
    accepted("R4", "the fourth", lambda: classify(admin, paper, result, 4, as_json(fourth, 4)))
    late = as_json(third, 3)
    refused(
        "R4",
        "a revision before the last classified",
        lambda: classify(admin, paper, result, 3, late),
    )
    seqs = [
        row[0]
        for row in admin.execute(
            "SELECT revision FROM trading.sim_classifications WHERE result_id = %s ORDER BY seq",
            (result,),
        ).fetchall()
    ]
    check("R4", seqs == [1, 2, 4], f"the order of seq: {seqs}")


# The correction --------------------------------------------------------------------------


def test_a_correction_is_one_transition(admin: psycopg.Connection) -> None:
    libro, paper, result = booked_position(admin)
    add_evidence(admin, paper, result, 2)
    fixed = correction(libro, result, 2, 1, "5")
    first = clasificar(1, FINAL, None, Rama("b1", D("-11")), None)
    second = clasificar(2, FINAL, None, Rama("b2", D("-16")), first)
    done = correct(admin, paper, result, 2, 1, payload(fixed), as_json(second, 2))
    check("R5", done["event_id"] == fixed.event_id and done["seq"] == 2, f"the transition {done}")
    again = correct(admin, paper, result, 2, 1, payload(fixed), as_json(second, 2))
    check("R1", again == done, f"the retry gives the original answer, its seq too: {again}")
    # F5E2B-01: the whole request identifies the transition, the classification and the base
    # included.
    changed = as_json(second, 2)
    changed["branch"] = {"id": "b9", "res": "-16"}
    for what, run in (
        (
            "another classification",
            lambda: correct(admin, paper, result, 2, 1, payload(fixed), changed),
        ),
        ("no classification", lambda: correct(admin, paper, result, 2, 1, payload(fixed))),
        (
            "another base",
            lambda: correct(admin, paper, result, 2, 2, payload(fixed), as_json(second, 2)),
        ),
    ):
        refused("R1", f"the retry with {what}", run, True)
    linked = call(
        admin,
        "SELECT revision FROM trading.sim_result_events WHERE event_id = %s",
        fixed.event_id,
    )
    check("R5", linked == 2, f"the correction is linked with the revision {linked}")
    check("R5", rows(admin, "sim_classifications", result) == 2, "one classification more")
    refused(
        "R2",
        "a correction linked again",
        lambda: link(admin, paper, result, [fixed.event_id]),
    )


def test_a_correction_with_another_request_or_an_old_base_books_nothing(
    admin: psycopg.Connection,
) -> None:
    libro, paper, result = booked_position(admin)
    add_evidence(admin, paper, result, 2)
    add_evidence(admin, paper, result, 3)
    before = counts(admin, paper)
    other_result = correction(libro, uuid.uuid4(), 2, 1, "5")
    refused(
        "R5",
        "the request of another result",
        lambda: correct(admin, paper, result, 2, 1, payload(other_result)),
    )
    other_revision = correction(libro, result, 3, 1, "5")
    refused(
        "R5",
        "the request of another revision",
        lambda: correct(admin, paper, result, 2, 1, payload(other_revision)),
    )
    check("R5", counts(admin, paper) == before, "a refused correction booked something")
    two = correction(libro, result, 2, 1, "5")
    first_two = correct(admin, paper, result, 2, 1, payload(two))
    other_amount = correction(libro, result, 2, 1, "7")
    refused(
        "R1",
        "the revision 2 corrected otherwise",
        lambda: correct(admin, paper, result, 2, 1, payload(other_amount)),
        True,
    )
    after_two = counts(admin, paper)
    stale = correction(libro, result, 3, 1, "2")
    refused("R5", "an obsolete base", lambda: correct(admin, paper, result, 3, 1, payload(stale)))
    check("R5", counts(admin, paper) == after_two, "an obsolete base booked something")
    three = correction(libro, result, 3, 2, "2")
    done = correct(admin, paper, result, 3, 2, payload(three))
    check("R5", done["event_id"] == three.event_id and done["seq"] is None, "no classification")
    again_two = correct(admin, paper, result, 2, 1, payload(two))
    check("R1", again_two == first_two, f"a retry after a later correction: {again_two}")


# Insert-only, and only the broker executes ------------------------------------------------


def test_the_tables_are_insert_only(admin: psycopg.Connection) -> None:
    _, paper, result = booked_position(admin)
    for table in TABLES:
        refused(
            "R7",
            f"UPDATE of {table}",
            lambda t=table: admin.execute(
                f"UPDATE trading.{t} SET result_id = result_id WHERE result_id = %s", (result,)
            ),
        )
        refused(
            "R7",
            f"DELETE of {table}",
            lambda t=table: admin.execute(
                f"DELETE FROM trading.{t} WHERE result_id = %s", (result,)
            ),
        )
        refused(
            "R7", f"TRUNCATE of {table}", lambda t=table: admin.execute(f"TRUNCATE trading.{t}")
        )
    check("R7", rows(admin, "sim_results", result) == 1 and paper > 0, "a row changed")


def test_only_the_broker_executes_three_of_the_functions(admin: psycopg.Connection) -> None:
    for role in LOGIN_ROLES:
        for function in FUNCTIONS:
            can = call(admin, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", role, function)
            may = role == "kbot_broker" and function in BROKER_EXECUTES
            check("R7", can == may, f"{role} and the EXECUTE of {function}: {can}")
        for table in TABLES:
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                can = call(
                    admin,
                    "SELECT has_table_privilege(%s, %s, %s)",
                    role,
                    f"trading.{table}",
                    privilege,
                )
                check("R7", not can, f"{role} has {privilege} on {table}")


# F5E2B-02 to F5E2B-04 ---------------------------------------------------------------------


def test_the_retry_of_an_evidence_keeps_its_horizon(admin: psycopg.Connection) -> None:
    _, paper, result = booked_position(admin)
    add_evidence(admin, paper, result, 2)
    accepted("R1", "the same evidence again", lambda: add_evidence(admin, paper, result, 2))
    refused(
        "R1",
        "the same bytes with another horizon",
        lambda: add_evidence(admin, paper, result, 2, until=UNTIL + timedelta(hours=9)),
        True,
    )


def test_a_chain_never_takes_a_missing_predecessor(admin: psycopg.Connection) -> None:
    _, paper, result = booked_position(admin)
    text = "una revisión suelta"
    refused(
        "R3",
        "a revision 2 without its predecessor",
        lambda: admin.execute(
            "INSERT INTO trading.sim_evidence"
            " (result_id, revision, previous, evidence, evidence_sha256, available_until)"
            " VALUES (%s, 2, NULL, %s, %s, %s)",
            (result, text, hashlib.sha256(text.encode("utf-8")).hexdigest(), UNTIL),
        ),
        because='violates check constraint "sim_evidence_check"',
    )
    first = admin.execute(
        "SELECT * FROM trading.sim_classifications WHERE result_id = %s AND seq = 1", (result,)
    )
    names = [d.name for d in first.description or ()]
    row = dict(zip(names, first.fetchone() or (), strict=True))
    add_evidence(admin, paper, result, 2)
    row.update(seq=2, previous_seq=None, revision=2)
    del row["recorded_at"]
    columns = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    refused(
        "R4",
        "a classification 2 without its predecessor",
        lambda: admin.execute(
            f"INSERT INTO trading.sim_classifications ({columns}) VALUES ({marks})",
            [Jsonb(v) if isinstance(v, dict) else v for v in row.values()],
        ),
        because='violates check constraint "sim_classifications_check"',
    )


def test_a_range_is_null_or_a_whole_pair(admin: psycopg.Connection) -> None:
    _, paper, result = booked_position(admin)
    add_evidence(admin, paper, result, 2)
    first = clasificar(1, FINAL, None, Rama("b1", D("-11")), None)
    bounded = as_json(clasificar(2, PARTIAL, (D("1"), D("-1")), Rama("b2", D("-1")), first), 2)
    for what, shape in (
        ("three ends", ["1", "-1", "x"]),
        ("no ends", []),
        ("null ends", [None, None]),
        ("numbers, not text", [1, -1]),
    ):
        malformed = dict(bounded, range=shape)
        refused(
            "R4",
            f"a range with {what}",
            lambda m=malformed: classify(admin, paper, result, 2, m),
            because="a malformed range",
        )
    accepted("R4", "the whole pair", lambda: classify(admin, paper, result, 2, bounded))


def test_every_amount_is_finite(admin: psycopg.Connection) -> None:
    """F5E2B-05: numeric admits NaN and the infinities, and NaN compares as the greatest."""
    _, paper, result = booked_position(admin)
    add_evidence(admin, paper, result, 2)
    first = clasificar(1, FINAL, None, Rama("b1", D("-11")), None)
    bounded = as_json(clasificar(2, PARTIAL, (D("1"), D("-1")), Rama("b2", D("-1")), first), 2)
    final = as_json(clasificar(2, FINAL, None, Rama("b2", D("-12")), first), 2)
    before = rows(admin, "sim_classifications", result)
    for bad in ("NaN", "Infinity", "-Infinity"):
        for what, shape, because in (
            ("the best end", dict(bounded, range=[bad, "-1"]), "not finite"),
            ("the worst end", dict(bounded, range=["1", bad]), "not finite"),
            ("the branch", dict(final, branch={"id": "b2", "res": bad}), "not finite"),
            ("the retained branch", dict(final, retained_branch={"id": "b2", "res": bad}), ""),
            ("the retained worst", dict(bounded, retained_worst=bad), ""),
        ):
            refused(
                "R4",
                f"{bad} in {what}",
                lambda s=shape: classify(admin, paper, result, 2, s),
                because=because,
            )
    check("R4", rows(admin, "sim_classifications", result) == before, "a row was left")
    # The table refuses them by itself, whoever inserts.
    first_row = admin.execute(
        "SELECT * FROM trading.sim_classifications WHERE result_id = %s AND seq = 1", (result,)
    )
    names = [d.name for d in first_row.description or ()]
    row = dict(zip(names, first_row.fetchone() or (), strict=True))
    del row["recorded_at"]
    row.update(seq=2, previous_seq=1, revision=2, branch_res=D("NaN"))
    columns = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    refused(
        "R4",
        "a NaN inserted directly",
        lambda: admin.execute(
            f"INSERT INTO trading.sim_classifications ({columns}) VALUES ({marks})",
            [Jsonb(v) if isinstance(v, dict) else v for v in row.values()],
        ),
        because='violates check constraint "sim_classifications_finitas"',
    )
    accepted("R4", "the finite pair", lambda: classify(admin, paper, result, 2, bounded))
