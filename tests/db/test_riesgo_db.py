"""The layer of the risk in PostgreSQL (02 §7.5; F5-E5a, part 1), in the PostgreSQL of the CI:
the lock of the account, the state of the risk with its evaluations and effects, the actions of
the owner, the parameter sets, the halts and the persistent events.

Each test works on paper accounts and consumers of its own, so it can run again on the same
database (the mutants do it).
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.core import jcs
from kbot.core.instancia import INSTANCE, KUCOIN
from kbot.db.roles import LOGIN_ROLES, OWNER
from tests.db.test_alimento import batch_after, write
from tests.db.test_ledger import book, new_paper
from tests.db.test_resultados import accepted, call, check, refused
from tests.unit.ledger.escenarios import SEQUENCES
from tools import grant_policy

pytestmark = pytest.mark.db

# The rules of these tests, as "Rn | what failed", are those of 02 §7.5.13:
#   R1 the chain; R2 the idempotency; R6 the effects; R8 the lock; R9 the events;
#   R10 the permissions. R13 here is only the parameter set in force and the halts.

Connect = Callable[..., psycopg.Connection]
TABLES = grant_policy.RISK_TABLES
# Part 2: they are tested in test_intenciones_db.py, which writes a row in each one.
LIFE_TABLES = grant_policy.RISK_LIFE_TABLES
BOOKING_TABLES = grant_policy.RISK_BOOKING_TABLES
RECORD = "SELECT trading.record_evaluation(%s, %s)"
LOCK = "SELECT trading.lock_account(%s, %s)"


@pytest.fixture(scope="module", autouse=True)
def feed_partitions(connect: Connect) -> None:
    with connect("kbot_archive") as conn:
        conn.execute("SELECT market.feed_prepare_partitions()")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical(value: object) -> str:
    return jcs.canonicalize(value).decode("utf-8")


def one(conn: psycopg.Connection, sql: str, *args: Any) -> tuple[Any, ...]:
    row = conn.execute(sql, args).fetchone()
    assert row is not None
    return row


@contextmanager
def locked(conn: psycopg.Connection, paper: int, kind: str = "riesgo") -> Iterator[datetime]:
    """One transaction with the account taken; gives its instant."""
    with conn.transaction():
        yield call(conn, LOCK, paper, kind)


def broker(conn: psycopg.Connection, paper: int, writer: psycopg.Connection | None = None) -> None:
    """The session of svc-broker in this connection (§7.7.2), as if it had begun before anything
    of the account. Written by hand: the tests have many accounts in a connection, and more than
    one broker of an account, which ``ops.begin_session`` does not admit. With ``writer``, the
    connection that writes it, if this one is of the service and may not: the number of this one is
    then read from a real session of it, for another account."""
    mine = f"broker-{paper}-"
    if (call(conn, "SELECT current_setting('kbot.session.broker', true)") or "").startswith(mine):
        return
    if writer is None:
        number = call(conn, "SELECT ops.this_connection()")
    else:
        other = f"broker-{uuid.uuid4().hex}"
        call(conn, "SELECT ops.begin_session(%s, %s)", opened(writer), other)
        number = call(writer, "SELECT connection FROM ops.sessions WHERE run_id = %s", other)
    run = f"{mine}{number}"
    (writer or conn).execute(
        "INSERT INTO ops.sessions (run_id, service, paper_account_id, connection, backend_pid,"
        " after_evaluation, after_beat, started_at)"
        " VALUES (%s, 'svc-broker', %s, %s, %s, 0, 0, clock_timestamp()) ON CONFLICT DO NOTHING",
        (run, paper, number, conn.info.backend_pid),
    )
    conn.execute("SELECT set_config('kbot.session.broker', %s, false)", (run,))


def whole_round(conn: psycopg.Connection, paper: int) -> None:
    """The account, no longer half settled (§7.7.1), as a complete round of svc-broker leaves it:
    the actions of the owner on its valuation wait for one."""
    if call(conn, "SELECT max(batch_id) FROM market.feed_batches") is None:
        write(conn, batch_after(conn, datetime.now(UTC)))
    conn.execute(
        "INSERT INTO trading.account_rounds (paper_account_id, seq, half_settled, cause, batch_id)"
        " SELECT %(paper)s, 1 + coalesce((SELECT max(seq) FROM trading.account_rounds"
        " WHERE paper_account_id = %(paper)s), 0), false, 'ronda',"
        " (SELECT max(batch_id) FROM market.feed_batches)",
        {"paper": paper},
    )


def opened(conn: psycopg.Connection) -> int:
    """A new paper account, with only its event apertura."""
    return book(conn, SEQUENCES["spot"](f"riesgo-{uuid.uuid4().hex}"), 1)


def state_text(version: int, note: str = "", unreliable: bool = False) -> str:
    return canonical({"note": note, "unreliable": unreliable, "version": version})


# what a set says of its exchange (02 §7.12.7, KS6): one of KuCoin says nothing, as before
OF_THE_EXCHANGE = {} if INSTANCE.name == KUCOIN else {"exchange": INSTANCE.name}


def parameter_set(version: str = "v1") -> dict[str, Any]:
    body = canonical({"conjunto": version} | OF_THE_EXCHANGE)
    calibration = canonical({"captura": ["comisiones.json"], "de": version})
    capture = canonical({"comisiones": version})
    return {
        "version": version,
        "body": body,
        "body_sha256": sha(body),
        "approved_commit": "a" * 40,
        "calibration": calibration,
        "calibration_sha256": sha(calibration),
        "captures": [{"name": "comisiones.json", "body": capture, "body_sha256": sha(capture)}],
    }


def effect(kind: str, identity: str, note: str = "") -> dict[str, str]:
    return {"kind": kind, "identity": identity, "data": canonical({"note": note})}


class Risk:
    """The service, as F5-E5b will be: what it knows of an account, and its evaluations."""

    def __init__(self, conn: psycopg.Connection, paper: int | None = None) -> None:
        self.conn = conn
        self.paper = opened(conn) if paper is None else paper
        self.seq: int | None = None
        self.state = ""
        self.set_sha256 = ""
        self.run = "run-1"

    def request(self, at: datetime, /, **changes: Any) -> dict[str, Any]:
        """An evaluation that changes nothing, or what ``changes`` say."""
        text = changes.pop("text", self.state)
        chosen = changes.pop("parameter_set", None)
        record = canonical({"registro": uuid.uuid4().hex})
        snapshot = canonical({"foto": uuid.uuid4().hex})
        data = {
            "evaluation_id": str(uuid.uuid4()),
            "at": at.isoformat(),
            "run_id": self.run,
            "base_seq": self.seq,
            "state": {
                "origin": changes.pop("origin", "guardado"),
                "text": text,
                "sha256": sha(text),
            },
            "snapshot": snapshot,
            "snapshot_sha256": sha(snapshot),
            "record": record,
            "record_sha256": sha(record),
            "parameters_sha256": chosen["body_sha256"] if chosen else self.set_sha256,
            "limits_sha256": sha("limites"),
            "effects": [],
            "actions": [],
            "parameter_set": chosen,
        }
        assert set(changes) <= set(data)
        return data | changes

    def send(self, data: dict[str, Any]) -> Any:
        return call(self.conn, RECORD, self.paper, Jsonb(data))

    def evaluate(self, rule: str = "R1", **changes: Any) -> dict[str, Any]:
        """An evaluation that must be recorded: a refusal is a failure of ``rule``."""

        def run() -> tuple[dict[str, Any], Any]:
            with locked(self.conn, self.paper) as at:
                data = self.request(at, **changes)
                return data, self.send(data)

        data, answer = accepted(rule, "an evaluation", run)
        self.seq = answer["state_seq"]
        self.state = data["state"]["text"]
        self.set_sha256 = data["parameters_sha256"]
        return {**answer, "request": data}

    def begin(self) -> dict[str, Any]:
        """The first evaluation of a new account."""
        return self.evaluate(
            origin="cuenta_nueva", text=state_text(0), parameter_set=parameter_set()
        )

    def refused(self, rule: str, what: str, because: str = "", **changes: Any) -> None:
        def run() -> None:
            with locked(self.conn, self.paper) as at:
                self.send(self.request(at, **changes))

        refused(rule, what, run, because=because)


@pytest.fixture
def risk(admin: psycopg.Connection) -> Risk:
    service = Risk(admin)
    accepted("R1", "the first evaluation of a new account", service.begin)
    return service


def states(conn: psycopg.Connection, paper: int) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT seq, previous_seq, origin, version, state FROM trading.risk_states"
        " WHERE paper_account_id = %s ORDER BY seq",
        (paper,),
    ).fetchall()


def written(conn: psycopg.Connection, paper: int) -> list[int]:
    """How many rows of each table with an account are of ``paper``."""
    out = []
    for table in TABLES:
        if table in ("ops.event_claims", "ops.event_results", "ops.event_resolutions"):
            continue
        if table == "trading.result_resolution_ends":
            continue
        if table in (*grant_policy.RISK_FEE_TABLES, *grant_policy.QUIET_TABLES):  # of no account
            continue
        out.append(call(conn, f"SELECT count(*) FROM {table} WHERE paper_account_id = %s", paper))
    return out


# R1: the chain ---------------------------------------------------------------------------


def test_the_states_follow_one_another(risk: Risk) -> None:
    same = risk.evaluate()
    check("R1", same["state_seq"] == 1, "an evaluation without changes gives a new state")
    risk.evaluate(text=state_text(1, "a"))
    risk.evaluate(text=state_text(2, "b"))
    rows = states(risk.conn, risk.paper)
    check(
        "R1",
        [r[:4] for r in rows]
        == [(1, None, "cuenta_nueva", 0), (2, 1, "guardado", 1), (3, 2, "guardado", 2)],
        f"the chain: {rows}",
    )
    check("R1", rows[-1][4] == state_text(2, "b"), "the state does not keep its bytes")
    bases = risk.conn.execute(
        "SELECT base_seq, state_seq FROM trading.risk_evaluations"
        " WHERE paper_account_id = %s ORDER BY seq",
        (risk.paper,),
    ).fetchall()
    check("R1", bases == [(None, 1), (1, 1), (1, 2), (2, 3)], f"the evaluations: {bases}")


def test_a_state_that_does_not_follow_is_refused(risk: Risk) -> None:
    before = written(risk.conn, risk.paper)
    risk.refused("R1", "a base that is not the last", "estado_de_partida", base_seq=7)
    risk.refused("R1", "without a base", "estado_de_partida", base_seq=None)
    risk.refused("R1", "a version skipped", "cadena: the version", text=state_text(2, "x"))
    risk.refused("R1", "a version repeated", "cadena: the version", text=state_text(0, "x"))
    risk.refused(
        "R1", "a new account twice", "is not new", origin="cuenta_nueva", text=state_text(0, "x")
    )
    risk.refused(
        "R1",
        "a lost state that is reliable",
        "after a lost state",
        origin="estado_perdido",
        text=state_text(0, "x"),
    )
    risk.refused("R1", "an unknown origin", "unknown origin", origin="otro")
    check("R1", written(risk.conn, risk.paper) == before, "a refused evaluation left something")


def test_two_evaluations_from_the_same_state_do_not_both_change_it(risk: Risk) -> None:
    old = risk.seq
    risk.evaluate(text=state_text(1, "a"))
    risk.refused(
        "R1", "the second one", "estado_de_partida", base_seq=old, text=state_text(1, "otro")
    )


@pytest.mark.parametrize("part", ["state", "record", "snapshot"])
def test_the_hashes_are_computed_again(risk: Risk, part: str) -> None:
    wrong = sha("otra cosa")
    if part == "state":
        text = state_text(1, "a")
        changes: dict[str, Any] = {"state": {"origin": "guardado", "text": text, "sha256": wrong}}
    else:
        changes = {f"{part}_sha256": wrong}
    risk.refused("R1", f"the hash of the {part}", "huella", **changes)


def test_an_account_is_new_only_with_its_opening(admin: psycopg.Connection) -> None:
    def is_new(paper: int) -> Any:
        return call(admin, "SELECT trading.account_is_new(%s)", paper)

    fresh = opened(admin)
    check("R1", is_new(fresh) is True, "an account with only its opening is not new")
    check("R1", is_new(new_paper(admin)) is False, "an account without an opening is new")
    used = book(admin, SEQUENCES["spot"](f"riesgo-{uuid.uuid4().hex}"), 2)
    check("R1", is_new(used) is False, "an account with more events is new")
    service = Risk(admin, used)
    service.refused(
        "R1",
        "a new state in a used account",
        "is not new",
        origin="cuenta_nueva",
        text=state_text(0),
        parameter_set=parameter_set(),
    )
    accepted(
        "R1",
        "a lost state in a used account",
        lambda: service.evaluate(
            origin="estado_perdido",
            text=state_text(0, "", True),
            parameter_set=parameter_set(),
        ),
    )
    Risk(admin, fresh).begin()
    check("R1", is_new(fresh) is False, "an account with evaluations is new")


def test_a_lost_state_starts_again_and_the_chain_goes_on(risk: Risk) -> None:
    risk.evaluate(text=state_text(1, "a"))
    risk.evaluate(origin="estado_perdido", text=state_text(0, "", True))
    risk.evaluate(text=state_text(1, "b", True))
    rows = [(r[0], r[2], r[3]) for r in states(risk.conn, risk.paper)]
    check(
        "R1",
        rows
        == [
            (1, "cuenta_nueva", 0),
            (2, "guardado", 1),
            (3, "estado_perdido", 0),
            (4, "guardado", 1),
        ],
        f"the chain after a lost state: {rows}",
    )


def test_a_broken_state_is_not_a_base(risk: Risk) -> None:
    with risk.conn.transaction():
        risk.conn.execute("SET LOCAL session_replication_role = replica")
        risk.conn.execute(
            "UPDATE trading.risk_states SET state = %s WHERE paper_account_id = %s",
            (state_text(0, "corrupto"), risk.paper),
        )
    risk.refused("R1", "a base with other bytes", "it is broken", text=state_text(1, "a"))
    accepted(
        "R1",
        "a lost state after a broken one",
        lambda: risk.evaluate(origin="estado_perdido", text=state_text(0, "", True)),
    )


def snapshots(risk: Risk) -> list[bool]:
    rows = risk.conn.execute(
        "SELECT snapshot IS NOT NULL FROM trading.risk_evaluations"
        " WHERE paper_account_id = %s ORDER BY seq",
        (risk.paper,),
    ).fetchall()
    return [row[0] for row in rows]


def test_the_snapshot_is_kept_by_its_rule(risk: Risk) -> None:
    """§7.5.5. The hour may change between two evaluations of the test: it is repeated."""
    for _ in range(3):
        first = risk.evaluate()
        quiet = risk.evaluate()
        hours = [e["request"]["at"][:13] for e in (first, quiet)]
        if hours[0] == hours[1]:
            break
    check("R1", snapshots(risk)[-1] is False, "a quiet evaluation keeps its snapshot")
    check("R1", quiet["snapshot_kept"] is False, "the answer does not say it")
    risk.evaluate(text=state_text(1, "a"))
    check("R1", snapshots(risk)[-1], "a change of state without its snapshot")
    risk.evaluate(effects=[effect("alerta", "foto")])
    check("R1", snapshots(risk)[-1], "an effect without its snapshot")
    risk.run = "run-2"
    risk.evaluate()
    check("R1", snapshots(risk)[-1], "the first of a run without its snapshot")
    risk.conn.execute(
        "INSERT INTO trading.risk_evaluations (evaluation_id, paper_account_id, kind,"
        " evaluated_at, run_id, base_seq, state_seq, snapshot_sha256, record, record_sha256,"
        " parameters_sha256, limits_sha256, request_sha256, repeated_effects)"
        " SELECT %s, paper_account_id, kind, evaluated_at - interval '1 hour', run_id, base_seq,"
        " state_seq, snapshot_sha256, record, record_sha256, parameters_sha256, limits_sha256,"
        " request_sha256, '[]' FROM trading.risk_evaluations WHERE paper_account_id = %s"
        " ORDER BY seq DESC LIMIT 1",
        (uuid.uuid4(), risk.paper),
    )
    risk.evaluate()
    check("R1", snapshots(risk)[-1], "the first of an hour without its snapshot")


# R1: the actions of the owner -------------------------------------------------------------


def act(conn: psycopg.Connection, paper: int, **action: Any) -> Any:
    with locked(conn, paper, "propietario"):
        return call(conn, "SELECT trading.record_owner_action(%s, %s)", paper, Jsonb(action))


def result(audit: str, kind: str, applied: bool = True) -> dict[str, Any]:
    return {"audit_id": audit, "kind": kind, "applied": applied, "reason": "prueba"}


def test_every_pending_action_has_one_result(risk: Risk) -> None:
    whole_round(risk.conn, risk.paper)
    b, a = (f"{x}-{uuid.uuid4().hex}" for x in "ba")
    act(risk.conn, risk.paper, audit_id=b, kind="reiniciar_pico")
    act(risk.conn, risk.paper, audit_id=a, kind="reanudar_parada")
    first, second = result(a, "reanudar_parada", False), result(b, "reiniciar_pico")
    risk.refused("R1", "without the pending actions", "acciones: pending")
    risk.refused("R1", "with one of them", "acciones: pending", actions=[first])
    risk.refused("R1", "in another order", "acciones: pending", actions=[second, first])
    risk.refused(
        "R1",
        "with another kind",
        "of another kind",
        actions=[first, result(b, "reanudar_parada")],
    )
    risk.evaluate(actions=[first, second])
    rows = risk.conn.execute(
        "SELECT audit_id, applied FROM trading.owner_action_results"
        " WHERE paper_account_id = %s ORDER BY audit_id",
        (risk.paper,),
    ).fetchall()
    check("R1", rows == [(a, False), (b, True)], f"the results: {rows}")
    check("R1", snapshots(risk)[-1], "an action applied without its snapshot")
    risk.refused("R1", "a result twice", "acciones: pending", actions=[first])
    accepted("R1", "the next evaluation", risk.evaluate)


def test_a_restored_state_makes_the_version_jump(risk: Risk) -> None:
    audit = f"r-{uuid.uuid4().hex}"
    act(
        risk.conn,
        risk.paper,
        audit_id=audit,
        kind="restablecer_estado",
        restored=state_text(41, "copia"),
    )
    done = [result(audit, "restablecer_estado")]
    risk.refused("R1", "the version of the base", "cadena", text=state_text(1, "r"), actions=done)
    risk.refused("R1", "the version of the copy", "cadena", text=state_text(41, "r"), actions=done)
    risk.evaluate(text=state_text(42, "r"), actions=done)
    risk.evaluate(text=state_text(43, "s"))
    versions = [r[3] for r in states(risk.conn, risk.paper)]
    check("R1", versions == [0, 42, 43], f"the versions: {versions}")


def test_a_restored_state_that_is_not_applied_changes_nothing(risk: Risk) -> None:
    audit = f"r-{uuid.uuid4().hex}"
    act(
        risk.conn,
        risk.paper,
        audit_id=audit,
        kind="restablecer_estado",
        restored=state_text(41, "copia"),
    )
    risk.refused(
        "R1",
        "a lost state with a rejected copy",
        "after a lost state",
        origin="estado_perdido",
        text=state_text(0, "x"),
        actions=[result(audit, "restablecer_estado", False)],
    )
    risk.evaluate(text=state_text(1, "a"), actions=[result(audit, "restablecer_estado", False)])
    check("R1", states(risk.conn, risk.paper)[-1][3] == 1, "the version of a rejected copy")


# R2: the idempotency ----------------------------------------------------------------------


def test_a_repeated_evaluation_gives_the_same_and_writes_nothing(risk: Risk) -> None:
    done = risk.evaluate(text=state_text(1, "a"), effects=[effect("alerta", "x")])
    risk.evaluate(text=state_text(2, "b"))
    before = written(risk.conn, risk.paper)

    def again() -> Any:
        with locked(risk.conn, risk.paper):
            return risk.send(done["request"])

    answer = accepted("R2", "the same evaluation later", again)
    check("R2", answer["recorded"] is False, "it is recorded again")
    check("R2", answer["state_seq"] == done["state_seq"], "it gives another state")
    check("R2", answer["snapshot_kept"] == done["snapshot_kept"], "it gives another answer")
    check("R2", written(risk.conn, risk.paper) == before, "it wrote something")

    def other() -> None:
        with locked(risk.conn, risk.paper):
            risk.send({**done["request"], "run_id": "otro"})

    refused("R2", "the same evaluation with another request", other, conflict=True)
    stranger = Risk(risk.conn)

    def elsewhere() -> None:
        with locked(risk.conn, stranger.paper):
            stranger.send(done["request"])

    refused("R2", "the same evaluation in another account", elsewhere, conflict=True)


def test_a_repeated_action_of_the_owner(risk: Risk) -> None:
    audit = f"a-{uuid.uuid4().hex}"
    for _ in range(2):
        given = accepted(
            "R2",
            "the same action",
            lambda: act(risk.conn, risk.paper, audit_id=audit, kind="reiniciar_pico"),
        )
        check("R2", given == audit, "another identity")
    total = call(risk.conn, "SELECT count(*) FROM trading.owner_actions WHERE audit_id = %s", audit)
    check("R2", total == 1, "the action is recorded twice")
    refused(
        "R2",
        "the same action with another kind",
        lambda: act(risk.conn, risk.paper, audit_id=audit, kind="reanudar_parada"),
        conflict=True,
    )


# R6: the effects --------------------------------------------------------------------------


def test_each_effect_is_applied_once(risk: Risk) -> None:
    alert = effect("alerta", "pico:1", "primera")
    ask = effect("peticion_propietario", "reanudar:1", "primera")
    mode = effect("modo_estrategias", "modo:1")
    first = risk.evaluate("R6", effects=[alert, ask, mode])
    again = risk.evaluate(
        "R6",
        effects=[
            effect("alerta", "pico:1", "segunda"),
            effect("peticion_propietario", "reanudar:1", "segunda"),
            effect("alerta", "pico:2"),
        ],
    )
    rows = risk.conn.execute(
        "SELECT kind, identity, data, evaluation_id::text FROM trading.risk_effects"
        " WHERE paper_account_id = %s ORDER BY kind, identity",
        (risk.paper,),
    ).fetchall()
    check(
        "R6",
        rows
        == [
            ("alerta", "pico:1", alert["data"], first["evaluation_id"]),
            ("alerta", "pico:2", canonical({"note": ""}), again["evaluation_id"]),
            ("modo_estrategias", "modo:1", mode["data"], first["evaluation_id"]),
            ("peticion_propietario", "reanudar:1", ask["data"], first["evaluation_id"]),
        ],
        f"the effects: {rows}",
    )
    events = risk.conn.execute(
        "SELECT dedupe_key, payload FROM ops.events WHERE paper_account_id = %s ORDER BY seq",
        (risk.paper,),
    ).fetchall()
    check(
        "R6",
        events
        == [
            (f"efecto:{risk.paper}:alerta:pico:1", alert["data"]),
            (f"efecto:{risk.paper}:alerta:pico:2", canonical({"note": ""})),
        ],
        f"the alerts: {events}",
    )
    asked = risk.conn.execute(
        "SELECT identity, data FROM ops.admin_requests WHERE paper_account_id = %s", (risk.paper,)
    ).fetchall()
    check("R6", asked == [("reanudar:1", ask["data"])], f"the requests: {asked}")
    repeated = call(
        risk.conn,
        "SELECT repeated_effects FROM trading.risk_evaluations WHERE evaluation_id = %s",
        again["evaluation_id"],
    )
    check(
        "R6",
        repeated == [["alerta", "pico:1"], ["peticion_propietario", "reanudar:1"]],
        f"the repeated ones: {repeated}",
    )


def test_an_effect_that_cannot_be_applied_aborts_everything(risk: Risk) -> None:
    before = written(risk.conn, risk.paper)
    risk.refused(
        "R6",
        "the expiry of a reservation that does not exist",
        "no reservation",
        text=state_text(1, "a"),
        effects=[effect("alerta", "z"), effect("caducar_reserva", f"caducar:{uuid.uuid4()}:x")],
    )
    risk.refused("R6", "an unknown effect", effects=[effect("otro", "z")])
    risk.refused("R6", "the same effect twice", effects=[effect("alerta", "z")] * 2)
    check("R6", written(risk.conn, risk.paper) == before, "a refused effect left something")


# R13: the parameter set and the halts -----------------------------------------------------


def test_an_evaluation_uses_the_set_in_force(admin: psycopg.Connection) -> None:
    service = Risk(admin)
    first = {"origin": "cuenta_nueva", "text": state_text(0)}
    service.refused("R13", "without any set", "conjunto", **first)
    service.set_sha256 = sha("ninguno")
    service.refused("R13", "with a set nobody recorded", "conjunto", **first)
    service.begin()
    service.refused("R13", "with another set", "conjunto", parameters_sha256=sha("otro"))
    new = parameter_set("v2")
    service.evaluate("R13", parameter_set=new)
    check("R13", snapshots(service)[-1], "a new set without its snapshot")
    service.refused(
        "R13", "with the previous set", "conjunto", parameters_sha256=parameter_set()["body_sha256"]
    )
    service.evaluate()
    rows = admin.execute(
        "SELECT s.seq, s.version, s.body, s.calibration, c.body FROM trading.parameter_sets s"
        " JOIN trading.parameter_captures c USING (paper_account_id, seq)"
        " WHERE paper_account_id = %s ORDER BY seq",
        (service.paper,),
    ).fetchall()
    check(
        "R13",
        rows
        == [
            (i, p["version"], p["body"], p["calibration"], p["captures"][0]["body"])
            for i, p in enumerate((parameter_set(), new), 1)
        ],
        f"the sets: {rows}",
    )


def test_a_set_with_other_bytes_is_refused(risk: Risk) -> None:
    good = parameter_set("v2")
    for what, change in (
        ("the calibration", {"calibration": "{}"}),
        ("no captures", {"captures": []}),
        ("a capture", {"captures": [{**good["captures"][0], "body": "{}"}]}),
        ("no body", {"body": None}),
    ):
        risk.refused("R13", what, "conjunto", parameter_set={**good, **change})
    risk.refused(
        "R13",
        "the body",
        "conjunto",
        parameter_set={**good, "body": "{}"},
        parameters_sha256=good["body_sha256"],
    )


def flags(conn: psycopg.Connection, paper: int) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT kind, raised, scope FROM ops.halt_flags WHERE paper_account_id = %s ORDER BY seq",
        (paper,),
    ).fetchall()


def halt(conn: psycopg.Connection, paper: int, lock: str, kind: str, raised: bool) -> Any:
    with locked(conn, paper, lock):
        if kind == "pausa_propietario":
            return call(conn, "SELECT ops.owner_halt(%s, %s, 'prueba')", paper, raised)
        if kind == "watchdog":  # through its actions (``test_actuaciones_db``)
            return call(conn, "SELECT ops.write_halt(%s, %s, %s, 'prueba')", paper, kind, raised)
        return call(conn, "SELECT ops.set_halt(%s, %s, %s, 'prueba')", paper, kind, raised)


def test_who_raises_and_who_clears_each_halt(admin: psycopg.Connection) -> None:
    allowed = {
        ("watchdog", "watchdog", True),
        ("riesgo", "watchdog", False),
        ("propietario", "watchdog", False),
        ("riesgo", "parametros", True),
        ("riesgo", "parametros", False),
        ("propietario", "pausa_propietario", True),
        ("propietario", "pausa_propietario", False),
    }
    raiser = {"watchdog": "watchdog", "parametros": "riesgo", "pausa_propietario": "propietario"}
    for kind, owner in raiser.items():
        for lock in ("riesgo", "broker", "barrido", "watchdog", "propietario"):
            for raised in (True, False):
                paper = opened(admin)
                if not raised:
                    halt(admin, paper, owner, kind, True)
                what = f"{lock} {'raises' if raised else 'clears'} {kind}"

                def run(p: int = paper, lk: str = lock, k: str = kind, r: bool = raised) -> Any:
                    return halt(admin, p, lk, k, r)

                if (lock, kind, raised) in allowed:
                    check("R13", accepted("R13", what, run) is True, f"{what}: no change")
                else:
                    refused("R13", what, run, because="sin_bloqueo")
    paper = opened(admin)

    for kind, lock in (("pausa_propietario", "propietario"), ("watchdog", "watchdog")):

        def as_service(k: str = kind, lk: str = lock) -> None:
            with locked(admin, paper, lk):
                call(admin, "SELECT ops.set_halt(%s, %s, true, 'x')", paper, k)

        refused("R13", f"a service raises {kind}", as_service, because="not of svc-risk")


def test_the_class_is_of_the_role_that_calls(admin: psycopg.Connection, connect: Connect) -> None:
    """F5E5A-02: the role gives the class. With the real roles, neither service takes a class of
    another, nor writes it by hand in the context of a lock of its own."""
    own = {"kbot_risk": {"riesgo", "barrido"}, "kbot_watchdog": {"watchdog"}}
    # what each one may not do: the flag, raised or not, and the class that would allow it
    foreign = {
        "kbot_risk": [("watchdog", True, "watchdog"), ("pausa_propietario", True, "propietario")],
        "kbot_watchdog": [
            ("watchdog", False, "riesgo"),
            ("parametros", True, "riesgo"),
            ("parametros", False, "riesgo"),
            ("pausa_propietario", True, "propietario"),
        ],
    }
    for role, classes in own.items():
        with connect(role) as conn:
            for kind in ("riesgo", "broker", "barrido", "watchdog", "propietario"):
                paper = opened(admin)

                def take(c: psycopg.Connection = conn, p: int = paper, k: str = kind) -> None:
                    with locked(c, p, k):
                        pass

                what = f"{role} with the class {kind}"
                if kind in classes:
                    accepted("R13", what, take)
                else:
                    refused("R13", what, take, because="clase_ajena")
            mine = min(classes, key=len)
            for flag, raised, kind in foreign[role]:
                paper = opened(admin)
                if not raised:
                    halt(admin, paper, "watchdog" if flag == "watchdog" else "riesgo", flag, True)
                before = flags(admin, paper)
                what = f"{role} {'raises' if raised else 'clears'} {flag}"

                def choosing(
                    c: psycopg.Connection = conn,
                    p: int = paper,
                    f: str = flag,
                    r: bool = raised,
                    k: str = kind,
                ) -> None:
                    with locked(c, p, k):
                        call(c, "SELECT ops.set_halt(%s, %s, %s, 'x')", p, f, r)

                def writing(
                    c: psycopg.Connection = conn,
                    p: int = paper,
                    f: str = flag,
                    r: bool = raised,
                    k: str = kind,
                    m: str = mine,
                ) -> None:
                    with locked(c, p, m):
                        c.execute(
                            "SELECT set_config('kbot.lock', replace(current_setting('kbot.lock'),"
                            " %s, %s), true)",
                            (f"|{m}|", f"|{k}|"),
                        )
                        call(c, "SELECT ops.set_halt(%s, %s, %s, 'x')", p, f, r)

                refused("R13", f"{what} choosing {kind}", choosing, because="clase_ajena")
                because = "not of svc-risk" if role == "kbot_risk" else "permission denied"
                refused("R13", f"{what} writing {kind}", writing, because=because)
                check("R13", flags(admin, paper) == before, f"{what}: something is recorded")
    # and with a function that both services may call, only the class of the lock tells who does
    register = "SELECT trading.register_intent(%s, '{}')"
    for role, mine, kind in (
        ("kbot_risk", "riesgo", "broker"),
        ("kbot_broker", "broker", "riesgo"),
    ):
        with connect(role) as conn:
            paper = opened(admin)

            def written(
                c: psycopg.Connection = conn, p: int = paper, m: str = mine, k: str = kind
            ) -> None:
                with locked(c, p, m):
                    c.execute(
                        "SELECT set_config('kbot.lock', replace(current_setting('kbot.lock'),"
                        " %s, %s), true)",
                        (f"|{m}|", f"|{k}|"),
                    )
                    call(c, register, p)

            refused("R13", f"{role} writing {kind}", written, because="clase_ajena")


def test_a_halt_already_raised_is_not_raised_again(admin: psycopg.Connection) -> None:
    paper = opened(admin)
    check("R13", halt(admin, paper, "riesgo", "watchdog", False) is False, "cleared from nothing")
    given = [
        halt(admin, paper, "watchdog", "watchdog", True),
        halt(admin, paper, "watchdog", "watchdog", True),
        halt(admin, paper, "riesgo", "parametros", True),
        halt(admin, paper, "riesgo", "watchdog", False),
        halt(admin, paper, "watchdog", "watchdog", True),
    ]
    check("R13", given == [True, False, True, True, True], f"what changed: {given}")
    check(
        "R13",
        flags(admin, paper)
        == [
            ("watchdog", True, "entradas"),
            ("parametros", True, "cuenta"),
            ("watchdog", False, "entradas"),
            ("watchdog", True, "entradas"),
        ],
        f"the halts: {flags(admin, paper)}",
    )


def test_an_account_without_parameters_leaves_its_alert(admin: psycopg.Connection) -> None:
    """§7.5.9: raising the halt writes its critical alert, once, in the same transaction."""
    paper = opened(admin)

    def alerts() -> list[tuple[Any, ...]]:
        return admin.execute(
            "SELECT e.kind, e.consumer, e.payload::jsonb ->> 'gravedad',"
            " e.payload::jsonb ->> 'parada', e.payload::jsonb ->> 'causa',"
            " e.dedupe_key = 'parada:' || f.seq"
            " FROM ops.events e JOIN ops.halt_flags f ON e.dedupe_key = 'parada:' || f.seq"
            " WHERE e.paper_account_id = %s ORDER BY e.seq",
            (paper,),
        ).fetchall()

    one = ("alerta", "alertas", "critica", "parametros", "prueba", True)
    for raised, expected in ((True, 1), (True, 1), (False, 1), (True, 2)):
        halt(admin, paper, "riesgo", "parametros", raised)
        check("R13", alerts() == [one] * expected, f"raised={raised}: {alerts()}")
    halt(admin, paper, "watchdog", "watchdog", True)
    check("R13", len(alerts()) == 2, "the halt of the watchdog leaves the alert of another")


# R8: the lock -----------------------------------------------------------------------------


def test_nothing_is_recorded_without_the_lock(risk: Risk) -> None:
    conn, other = risk.conn, opened(risk.conn)

    def plain() -> None:
        risk.send(risk.request(datetime.fromisoformat("2026-12-22T00:00:00+00:00")))

    refused("R8", "without a lock", plain, because="sin_bloqueo")

    def after_the_commit() -> None:
        with locked(conn, risk.paper) as at:
            pass
        with conn.transaction():
            risk.send(risk.request(at))

    refused("R8", "with the lock of another transaction", after_the_commit, because="sin_bloqueo")

    def another_account() -> None:
        with locked(conn, other) as at:
            risk.send(risk.request(at))

    refused("R8", "with another account", another_account, because="is not locked by this")
    for kind in ("broker", "barrido", "watchdog", "propietario"):

        def another_class(k: str = kind) -> None:
            with locked(conn, risk.paper, k) as at:
                risk.send(risk.request(at))

        refused("R8", f"with the class {kind}", another_class, because="sin_bloqueo: the class")

    def undone() -> None:
        with conn.transaction():
            with conn.transaction(force_rollback=True):
                at = call(conn, LOCK, risk.paper, "riesgo")
            risk.send(risk.request(at))

    refused("R8", "with a lock undone by its savepoint", undone, because="sin_bloqueo")


def forged(conn: psycopg.Connection, paper: int, at: str) -> None:
    conn.execute("SELECT set_config('kbot.lock', %s, true)", (f"{paper}|riesgo|{at}",))


def test_a_context_without_its_lock_is_refused(risk: Risk) -> None:
    conn = risk.conn

    def without_the_lock() -> None:
        with conn.transaction():
            now = call(conn, "SELECT clock_timestamp()")
            forged(conn, risk.paper, now.isoformat())
            risk.send(risk.request(now))

    refused("R8", "a forged context", without_the_lock, because="does not hold the lock")

    def of_another_transaction() -> None:
        with locked(conn, risk.paper) as at:
            old = at - timedelta(minutes=1)
            forged(conn, risk.paper, old.isoformat())
            risk.send(risk.request(old))

    refused("R8", "an old instant", of_another_transaction, because="of another transaction")

    def shared() -> None:
        high, low = halves(risk.paper)
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock_shared(%s::int4, %s::int4)", (high, low))
            now = call(conn, "SELECT clock_timestamp()")
            forged(conn, risk.paper, now.isoformat())
            risk.send(risk.request(now))

    refused("R8", "a shared lock", shared, because="does not hold the lock")


def test_the_instant_is_the_one_of_the_lock(risk: Risk) -> None:
    risk.refused("R8", "a foreign instant", "instante_ajeno", at="2026-12-22T00:00:00+00:00")
    risk.refused("R8", "without an instant", "instante_ajeno", at=None)
    with locked(risk.conn, risk.paper) as at:
        again = call(risk.conn, LOCK, risk.paper, "riesgo")
        started = call(risk.conn, "SELECT transaction_timestamp()")
    check("R8", again == at, "a second call gives another instant")
    check("R8", at >= started, "an instant before the transaction")


def test_a_transaction_takes_one_account_and_one_class(admin: psycopg.Connection) -> None:
    paper, other = opened(admin), opened(admin)

    def both(p: int, kind: str) -> None:
        with locked(admin, paper):
            call(admin, LOCK, p, kind)

    refused("R8", "two accounts", lambda: both(other, "riesgo"), because="already has the lock")
    refused("R8", "two classes", lambda: both(paper, "broker"), because="already has the lock")

    def alone(p: int | None, kind: str | None) -> None:
        with admin.transaction():
            call(admin, LOCK, p, kind)

    refused("R8", "an unknown class", lambda: alone(paper, "otra"), because="unknown class")
    refused("R8", "no class", lambda: alone(paper, None), because="unknown class")
    refused("R8", "no account", lambda: alone(None, "riesgo"), because="unknown class")
    refused("R8", "an account that is not there", lambda: alone(-1, "riesgo"), because="no paper")


def test_only_in_read_committed(risk: Risk, connect: Connect) -> None:
    with connect("postgres") as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ

        def lock() -> None:
            with conn.transaction():
                call(conn, LOCK, risk.paper, "riesgo")

        refused("R8", "the lock in REPEATABLE READ", lock, because="only in READ COMMITTED")


def waiting(conn: psycopg.Connection, pid: int) -> bool:
    for _ in range(100):
        if call(conn, "SELECT cardinality(pg_blocking_pids(%s)) > 0", pid):
            return True
        time.sleep(0.02)
    return False


def test_the_second_session_waits_and_reads_its_instant_after(risk: Risk, connect: Connect) -> None:
    given: list[Any] = []
    with connect("postgres") as second:
        pid = second.info.backend_pid

        def run() -> None:
            try:
                with locked(second, risk.paper) as at:
                    given.append(at)
                    given.append(
                        call(
                            second,
                            "SELECT count(*) FROM trading.risk_states WHERE paper_account_id = %s",
                            risk.paper,
                        )
                    )
            except psycopg.Error as error:
                given.append(error)

        thread = threading.Thread(target=run)
        with locked(risk.conn, risk.paper) as at:
            data = risk.request(at, text=state_text(1, "a"))
            risk.send(data)
            thread.start()
            blocked = waiting(risk.conn, pid)
            before = call(risk.conn, "SELECT clock_timestamp()")
        thread.join(10)
    check("R8", blocked, "the second session does not wait")
    check("R8", len(given) == 2 and given[0] > before, f"its instant is before the wait: {given}")
    check("R8", given[1] == 2, "it does not see what the first one committed")


def halves(paper: int) -> tuple[int, int]:
    """The two int4 of an account, computed apart from the function."""
    high, low = paper >> 32, paper & 0xFFFFFFFF
    return high, low - (1 << 32) if low >= 1 << 31 else low


def test_the_accounts_on_both_sides_of_int4(admin: psycopg.Connection, connect: Connect) -> None:
    """Accounts that share one half, or whose halves are at the limits of int4, do not share a
    lock, and none is refused."""
    high = random.randrange(1, 1 << 30)
    lows = (0, 1, (1 << 31) - 1, 1 << 31, (1 << 32) - 1)
    papers = [(h << 32) | low for h in (high, high + 1) for low in lows]
    for paper in papers:
        admin.execute(
            "INSERT INTO trading.paper_accounts (paper_account_id, name, capital)"
            " VALUES (%s, %s, 10000)",
            (paper, f"prueba-{uuid.uuid4().hex}"),
        )
    sessions = [connect("postgres", autocommit=False) for _ in papers]
    try:
        for conn, paper in zip(sessions, papers, strict=True):
            accepted(
                "R8", f"the lock of {paper}", lambda c=conn, p=paper: call(c, LOCK, p, "riesgo")
            )
            accepted(
                "R8",
                f"the check of {paper}",
                lambda c=conn, p=paper: call(
                    c, "SELECT trading.assert_lock(%s, ARRAY['riesgo'])", p
                ),
            )
            keys = conn.execute(
                "SELECT classid::int8, objid::int8 FROM pg_locks"
                " WHERE locktype = 'advisory' AND objsubid = 2 AND pid = pg_backend_pid()"
            ).fetchall()
            check("R8", keys == [(paper >> 32, paper & 0xFFFFFFFF)], f"the keys of {paper}: {keys}")
    finally:
        for conn in sessions:
            conn.rollback()
            conn.close()


# R9: the events ---------------------------------------------------------------------------


def consumer() -> str:
    """A consumer of this test: letters only, as its CHECK asks for."""
    return "prueba-" + "".join(chr(ord("a") + int(c, 16)) for c in uuid.uuid4().hex)


def emit(
    conn: psycopg.Connection,
    to: str,
    key: str | None = None,
    payload: str = "{}",
    risk: bool = False,
    paper: int | None = None,
) -> uuid.UUID:
    given: uuid.UUID = call(
        conn,
        "SELECT ops.emit_event(%s, %s, %s, 'prueba', %s, %s, 'c', NULL, %s, %s)",
        paper,
        "FUTURES" if risk else None,
        "XBTUSDTM" if risk else None,
        to,
        key or f"prueba:{uuid.uuid4().hex}",
        payload,
        risk,
    )
    return given


def claim(conn: psycopg.Connection, to: str, limit: int = 10) -> list[tuple[uuid.UUID, int]]:
    rows = accepted(
        "R9",
        "a claim",
        lambda: call(conn, "SELECT ops.claim_events(%s, 'run', %s)", to, limit),
    )
    return [(uuid.UUID(r["event_id"]), r["attempt"]) for r in rows]


def finish(
    conn: psycopg.Connection, event: uuid.UUID, attempt: int, outcome: str, error: str | None = None
) -> Any:
    return call(conn, "SELECT ops.finish_event(%s, %s, %s, %s)", event, attempt, outcome, error)


def ended(
    conn: psycopg.Connection, event: uuid.UUID, attempt: int, outcome: str, error: str | None = None
) -> None:
    accepted("R9", f"an end as {outcome}", lambda: finish(conn, event, attempt, outcome, error))


def results(conn: psycopg.Connection, event: uuid.UUID) -> list[tuple[int, str]]:
    return conn.execute(
        "SELECT attempt, outcome FROM ops.event_results WHERE event_id = %s ORDER BY recorded_at",
        (event,),
    ).fetchall()


def abandoned(conn: psycopg.Connection, event: uuid.UUID, attempts: range, ago: int = 60) -> None:
    """Attempts whose lease ended without a result."""
    for attempt in attempts:
        conn.execute(
            "INSERT INTO ops.event_claims VALUES (%s, %s, 'viejo',"
            " now() - %s * interval '1 second' - interval '30 seconds',"
            " now() - %s * interval '1 second')",
            (event, attempt, ago, ago),
        )


def retried(conn: psycopg.Connection, event: uuid.UUID, attempt: int, ago: float) -> None:
    """The attempt ended ``ago`` seconds ago with a reintentable."""
    conn.execute(
        "INSERT INTO ops.event_results VALUES (%s, %s, 'reintentable', NULL, 'x',"
        " clock_timestamp() - %s * interval '1 second')",
        (event, attempt, ago),
    )


def alerts(conn: psycopg.Connection, event: uuid.UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT dedupe_key, kind, consumer, is_risk, market, symbol FROM ops.events"
        " WHERE origin = %s",
        (event,),
    ).fetchall()


def test_an_event_is_completed_once(admin: psycopg.Connection) -> None:
    to = consumer()
    first, second = emit(admin, to), emit(admin, to)
    check("R9", claim(admin, to, 1) == [(first, 1)], "the first one is not claimed first")
    check("R9", claim(admin, to) == [(second, 1)], "a live lease is claimed again")
    ended(admin, first, 1, "completado")
    check("R9", results(admin, first) == [(1, "completado")], "no result")
    refused(
        "R9",
        "a second end",
        lambda: finish(admin, first, 1, "completado"),
        because="concesion_perdida",
    )
    refused(
        "R9",
        "an end without a claim",
        lambda: finish(admin, emit(admin, to), 1, "completado"),
        because="concesion_perdida",
    )
    refused(
        "R9",
        "an end of no event",
        lambda: finish(admin, uuid.uuid4(), 1, "completado"),
        because="no event",
    )


def test_a_completed_event_is_not_claimed_again(admin: psycopg.Connection) -> None:
    to = consumer()
    event = emit(admin, to)
    abandoned(admin, event, range(1, 2))
    check("R9", claim(admin, to) == [(event, 2)], "an abandoned attempt is not claimed again")
    ended(admin, event, 2, "completado")
    check("R9", claim(admin, to) == [], "a completed event is claimed")


def test_an_attempt_without_its_lease_cannot_end(admin: psycopg.Connection) -> None:
    to = consumer()
    event = emit(admin, to)
    abandoned(admin, event, range(1, 2))
    refused(
        "R9",
        "an end after its lease",
        lambda: finish(admin, event, 1, "completado"),
        because="concesion_perdida",
    )
    claim(admin, to)
    key = f"prueba:{uuid.uuid4().hex}"

    def effect_and_end() -> None:
        with admin.transaction():
            emit(admin, to, key)
            finish(admin, event, 1, "completado")

    refused("R9", "an end of an old attempt", effect_and_end, because="concesion_perdida")
    left = call(admin, "SELECT count(*) FROM ops.events WHERE dedupe_key = %s", key)
    check("R9", left == 0, "the effect stays without its end")
    accepted("R9", "the end of the last attempt", lambda: finish(admin, event, 2, "completado"))


@pytest.mark.parametrize("attempt", [1, 3, 5])
def test_a_retry_waits(admin: psycopg.Connection, attempt: int) -> None:
    """2, 8 and 32 s after the attempts 1, 3 and 5; the test leaves 1.5 s on each side."""
    to = consumer()
    early, late = emit(admin, to), emit(admin, to)
    for event, margin in ((early, -1.5), (late, 0.0)):
        abandoned(admin, event, range(1, attempt + 1))
        retried(admin, event, attempt, 2**attempt + margin)
    check("R9", claim(admin, to) == [(late, attempt + 1)], "the wait of a retry is not its own")


def test_a_reintentable_ends_its_lease(admin: psycopg.Connection) -> None:
    to = consumer()
    event = emit(admin, to)
    claim(admin, to)
    ended(admin, event, 1, "reintentable", "x")
    check("R9", claim(admin, to) == [], "a retry without its wait")
    refused(
        "R9",
        "an end after a retry",
        lambda: finish(admin, event, 1, "completado"),
        because="concesion_perdida",
    )


@pytest.mark.parametrize("last", ["abandono", "reintentable"])
def test_eight_attempts_and_the_event_fails(admin: psycopg.Connection, last: str) -> None:
    to = consumer()
    paper = opened(admin)
    event = emit(admin, to, risk=True, paper=paper)
    abandoned(admin, event, range(1, 8))
    check("R9", claim(admin, to) == [(event, 8)], "the abandoned attempts do not count")
    other = emit(admin, to, risk=True, paper=paper)
    abandoned(admin, other, range(1, 9), 400)
    if last == "reintentable":
        retried(admin, other, 8, 390)
    check("R9", claim(admin, to) == [], "a ninth attempt")
    check("R9", results(admin, other)[-1:] == [(8, "fallido")], "eight attempts and no end")
    check(
        "R9",
        alerts(admin, other)
        == [(f"fallido:{other}", "alerta", "alertas", False, "FUTURES", "XBTUSDTM")],
        f"its alert: {alerts(admin, other)}",
    )
    check("R9", claim(admin, to) == [], "a failed event is claimed")


def test_a_failure_gives_one_alert_and_its_own_none(admin: psycopg.Connection) -> None:
    to = consumer()
    event = emit(admin, to)
    claim(admin, to)
    ended(admin, event, 1, "fallido", "definitivo")
    check("R9", results(admin, event) == [(1, "fallido")], "no result")
    [(key, *_)] = alerts(admin, event)
    alert = call(admin, "SELECT event_id FROM ops.events WHERE dedupe_key = %s", key)
    admin.execute(
        "INSERT INTO ops.event_claims VALUES (%s, 1, 'run', now(), now() + interval '30 seconds')",
        (alert,),
    )
    ended(admin, alert, 1, "fallido", "tampoco")
    check("R9", alerts(admin, alert) == [], "the failure of an alert gives another alert")


def test_the_owner_resolves_a_failed_event(admin: psycopg.Connection) -> None:
    to = consumer()
    event = emit(admin, to)

    def resolve() -> Any:
        return call(admin, "SELECT ops.resolve_event(%s, 'visto')", event)

    refused("R9", "an event that did not fail", resolve, because="did not fail")
    claim(admin, to)
    ended(admin, event, 1, "fallido", "x")
    check("R9", [resolve(), resolve()] == [True, False], "resolved twice, or never")


def test_two_resolutions_at_once(admin: psycopg.Connection, connect: Connect) -> None:
    """F5E5A-04: the second one waits for the row of the event, and then sees the first one."""
    to = consumer()
    event = emit(admin, to)
    claim(admin, to)
    ended(admin, event, 1, "fallido", "x")
    given: list[Any] = []

    def resolve(conn: psycopg.Connection) -> Any:
        return call(conn, "SELECT ops.resolve_event(%s, 'visto')", event)

    with connect("postgres") as second:

        def run() -> None:
            try:
                given.append(resolve(second))
            except psycopg.Error as error:
                given.append(error.diag.message_primary or "")

        thread = threading.Thread(target=run)
        with admin.transaction():
            first = resolve(admin)
            thread.start()
            blocked = waiting(admin, second.info.backend_pid)
        thread.join(10)
        check("R9", blocked, "the second resolution does not wait")
        check("R9", (first, given) == (True, [False]), f"the two resolutions: {first}, {given}")
        check("R9", resolve(second) is False, "a later resolution is not false")
        rows = call(admin, "SELECT count(*) FROM ops.event_resolutions WHERE event_id = %s", event)
        check("R9", rows == 1, f"{rows} resolutions")
        second.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ

        def repeatable() -> None:
            with second.transaction():
                resolve(second)

        refused("R9", "in REPEATABLE READ", repeatable, because="only in READ COMMITTED")


def test_the_same_key_gives_the_same_event(admin: psycopg.Connection) -> None:
    to, key = consumer(), f"prueba:{uuid.uuid4().hex}"
    first = emit(admin, to, key, '{"a":1}')
    again = accepted("R2", "the same event", lambda: emit(admin, to, key, '{"a":1}'))
    check("R2", again == first, "another event with the same key")
    refused(
        "R2",
        "the same key with another payload",
        lambda: emit(admin, to, key, '{"a":2}'),
        conflict=True,
    )
    refused(
        "R2",
        "the same key for another consumer",
        lambda: emit(admin, consumer(), key, '{"a":1}'),
        conflict=True,
    )


def test_the_same_key_compares_every_argument(admin: psycopg.Connection) -> None:
    """F5E5A-03: a repeated event gives the first one only if all it says is the same."""
    paper, other = opened(admin), opened(admin)
    source, another = emit(admin, consumer()), emit(admin, consumer())
    full = {
        "p_paper_account": paper,
        "p_market": "FUTURES",
        "p_symbol": "XBTUSDTM",
        "p_correlation": "c",
        "p_origin": source,
        "p_is_risk": True,
    }
    empty = {**dict.fromkeys(full), "p_correlation": "c", "p_is_risk": False}
    changed = {
        "p_paper_account": other,
        "p_market": "SPOT",
        "p_symbol": "ETHUSDTM",
        "p_correlation": "d",
        "p_origin": another,
        "p_is_risk": False,
    }

    def send(to: str, key: str, given: dict[str, Any]) -> Any:
        return call(
            admin,
            "SELECT ops.emit_event(%s, %s, %s, 'prueba', %s, %s, %s, %s, '{}', %s)",
            given["p_paper_account"],
            given["p_market"],
            given["p_symbol"],
            to,
            key,
            given["p_correlation"],
            given["p_origin"],
            given["p_is_risk"],
        )

    def compared(name: str, first: dict[str, Any], value: Any) -> None:
        to, key = consumer(), f"prueba:{uuid.uuid4().hex}"
        event = accepted("R2", f"an event for {name}", lambda: send(to, key, first))
        again = accepted("R2", "the same event", lambda: send(to, key, first))
        check("R2", again == event, "another event with the same key")
        what = f"the same key with {name} {first[name]} and then {value}"
        refused("R2", what, lambda: send(to, key, {**first, name: value}), conflict=True)
        rows = call(admin, "SELECT count(*) FROM ops.events WHERE dedupe_key = %s", key)
        check("R2", rows == 1, f"{what}: {rows} events")

    for name, value in changed.items():
        compared(name, full, value)
    for name in ("p_paper_account", "p_market", "p_symbol", "p_origin"):
        compared(name, full, None)
        compared(name, empty, full[name])


def test_a_claim_is_of_one_session(admin: psycopg.Connection, connect: Connect) -> None:
    """While a claim is not committed, the others do not wait for it and do not take it."""
    to = consumer()
    first, second = emit(admin, to), emit(admin, to)
    with connect("postgres") as other:
        with admin.transaction():
            check("R9", claim(admin, to, 1) == [(first, 1)], "the first claim")
            got = claim(other, to)
            check("R9", got == [(second, 1)], f"the second session took {got}")
        check("R9", claim(other, to) == [], "a live lease is claimed by another session")


def test_no_event_is_claimed_twice_by_many_sessions(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """Many sessions on the same queue: each event has one attempt, and one session has it."""
    to = consumer()
    events = {emit(admin, to) for _ in range(60)}
    taken: list[tuple[uuid.UUID, int]] = []
    errors: list[BaseException] = []

    def work() -> None:
        try:
            with connect("postgres") as conn:
                empty = 0
                while empty < 3:
                    got = claim(conn, to, 2)
                    taken.extend(got)
                    empty = 0 if got else empty + 1
        except psycopg.Error as error:
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    check("R9", errors == [], f"a session fails: {errors}")
    check("R9", sorted(taken) == sorted((e, 1) for e in events), "an event taken twice, or never")


def test_two_ends_of_an_attempt_at_once(admin: psycopg.Connection, connect: Connect) -> None:
    """The second end waits for the row of the event, and then sees the first one."""
    to = consumer()
    event = emit(admin, to)
    claim(admin, to)
    given: list[str] = []
    with connect("postgres") as second:

        def run() -> None:
            try:
                finish(second, event, 1, "completado")
                given.append("")
            except psycopg.Error as error:
                given.append(error.diag.message_primary or "")

        thread = threading.Thread(target=run)
        with admin.transaction():
            finish(admin, event, 1, "completado")
            thread.start()
            blocked = waiting(admin, second.info.backend_pid)
        thread.join(10)
    check("R9", blocked, "the second end does not wait")
    check("R9", given[0].startswith("concesion_perdida"), f"the second end: {given}")


# R10: the permissions, and insert-only -----------------------------------------------------


def test_the_services_work_with_their_own_roles(
    admin: psycopg.Connection, connect: Connect
) -> None:
    paper = opened(admin)
    with connect("kbot_risk") as conn:
        check(
            "R10",
            accepted(
                "R10", "is it new", lambda: call(conn, "SELECT trading.account_is_new(%s)", paper)
            ),
            "the account is not new",
        )
        service = Risk(conn, paper)
        accepted("R10", "the first evaluation", service.begin)
        accepted(
            "R10",
            "an evaluation with effects",
            lambda: service.evaluate(
                text=state_text(1, "a"),
                effects=[effect("alerta", "a"), effect("peticion_propietario", "p")],
            ),
        )
        accepted("R10", "a halt", lambda: halt(conn, paper, "riesgo", "parametros", True))
    with connect("kbot_watchdog") as conn:
        accepted("R10", "is it new", lambda: call(conn, "SELECT trading.account_is_new(%s)", paper))
        refused(  # its halt goes with its actions (§7.7.7)
            "R10",
            "a halt of the watchdog without an action",
            lambda: halt(conn, paper, "watchdog", "watchdog", True),
            because="permission denied",
        )
    who = call(
        admin,
        "SELECT array_agg(recorded_by ORDER BY seq) FROM ops.halt_flags"
        " WHERE paper_account_id = %s",
        paper,
    )
    check("R10", who == ["kbot_risk"], f"who raised them: {who}")


def test_the_owner_works_with_its_own_role(risk: Risk) -> None:
    """F5E5A-01: its procedure as kbot_owner, that is not a superuser."""
    conn, paper = risk.conn, risk.paper
    to, audit = consumer(), f"a-{uuid.uuid4().hex}"
    event = emit(conn, to)
    claim(conn, to)
    ended(conn, event, 1, "fallido", "x")
    conn.execute("SET ROLE kbot_owner")
    try:
        given = accepted(
            "R10", "its action", lambda: act(conn, paper, audit_id=audit, kind="reiniciar_pico")
        )
        check("R10", given == audit, f"its action: {given}")
        for raised in (True, False):
            changed = accepted(
                "R10",
                "its pause",
                lambda r=raised: halt(conn, paper, "propietario", "pausa_propietario", r),
            )
            check("R10", changed is True, "its pause changes nothing")
        resolved = accepted(
            "R10", "its resolution", lambda: call(conn, "SELECT ops.resolve_event(%s, 'x')", event)
        )
        check("R10", resolved is True, "its resolution changes nothing")
        for kind in ("riesgo", "broker", "barrido", "watchdog"):
            refused(
                "R10",
                f"the owner with the class {kind}",
                lambda k=kind: halt(conn, paper, k, "parametros", True),
                because="clase_ajena",
            )
        refused(
            "R10",
            "a private function",
            lambda: call(conn, "SELECT ops.write_halt(%s, 'pausa_propietario', true, 'x')", paper),
            because="permission denied",
        )
    finally:
        conn.execute("RESET ROLE")


def test_each_service_only_executes_its_functions(admin: psycopg.Connection) -> None:
    executes = {
        "kbot_risk": {
            grant_policy.LOCK_ACCOUNT,
            grant_policy.ACCOUNT_IS_NEW,
            grant_policy.RECORD_EVALUATION,
            grant_policy.SET_HALT,
            grant_policy.REGISTER_INTENT,
            grant_policy.FIND_INTENT,
            grant_policy.REFUSE_INTENT,
            grant_policy.AUTHORIZE,
            grant_policy.EXPIRE_RESERVATION,
            grant_policy.RECORD_BRIDGE,
        },
        "kbot_watchdog": {
            grant_policy.LOCK_ACCOUNT,
            grant_policy.ACCOUNT_IS_NEW,
            grant_policy.CLAIM_EVENTS,
        },
        "kbot_broker": {
            grant_policy.LOCK_ACCOUNT,
            grant_policy.REGISTER_INTENT,
            grant_policy.CONSUME,
            grant_policy.EXPIRE_RESERVATION,
            grant_policy.FUNDING_INSTANTS,
            grant_policy.SETTLE_LOT,
            grant_policy.RECORD_CROSSING,
            grant_policy.BOOK_FUNDING,
            grant_policy.SETTLE_COMPONENT,
            grant_policy.RELEASE_LIFE,
        },
        "kbot_owner": {
            grant_policy.LOCK_ACCOUNT,
            grant_policy.OWNER_ACTION,
            grant_policy.OWNER_HALT,
            grant_policy.RESOLVE_EVENT,
        },
        "kbot_ingest": {grant_policy.RECORD_QUIET},
    }
    for role in (*LOGIN_ROLES, OWNER):
        for function in grant_policy.RISK_OWNED:
            can = call(admin, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", role, function)
            check(
                "R10",
                can == (function in executes.get(role, set())),
                f"{role} and the EXECUTE of {function}: {can}",
            )
        if role == OWNER:
            continue  # the owner of the tables: their triggers refuse it, as R10 tests
        for table in TABLES:
            can = call(
                admin,
                "SELECT has_table_privilege(%s, %s, 'INSERT, UPDATE, DELETE, TRUNCATE')",
                role,
                table,
            )
            check("R10", not can, f"{role} writes in {table}")


def test_every_table_is_insert_only(risk: Risk) -> None:
    """With a row in each table; TRUNCATE inside a transaction that is always undone."""
    conn, to = risk.conn, consumer()
    whole_round(conn, risk.paper)
    act(conn, risk.paper, audit_id=f"a-{uuid.uuid4().hex}", kind="reiniciar_pico")
    pending = call(
        conn, "SELECT audit_id FROM trading.owner_actions WHERE paper_account_id = %s", risk.paper
    )
    risk.evaluate(
        actions=[result(pending, "reiniciar_pico")],
        effects=[effect("peticion_propietario", "p")],
    )
    halt(conn, risk.paper, "riesgo", "parametros", True)
    event = emit(conn, to, paper=risk.paper)
    claim(conn, to)
    ended(conn, event, 1, "fallido", "x")
    call(conn, "SELECT ops.resolve_event(%s, 'visto')", event)
    for table in grant_policy.RISK_STATE_TABLES:
        column = "event_id" if table.startswith("ops.event") else "paper_account_id"
        value: Any = event if column == "event_id" else risk.paper
        present = call(conn, f"SELECT count(*) FROM {table} WHERE {column} = %s", value)
        check("R10", present > 0, f"{table}: no row to try to change")
        for what, sql, args in (
            ("UPDATE", f"UPDATE {table} SET {column} = {column} WHERE {column} = %s", (value,)),
            ("DELETE", f"DELETE FROM {table} WHERE {column} = %s", (value,)),
            ("TRUNCATE", f"TRUNCATE {table} CASCADE", None),
        ):

            def run(statement: str = sql, given: Any = args) -> None:
                with conn.transaction(force_rollback=True):
                    conn.execute(statement, given)

            refused("R10", f"{what} of {table}", run, because=f"{table}: insert-only, {what}")


def test_the_layer_keeps_valid_json(risk: Risk) -> None:
    """What the functions keep as text is what the service sent, byte by byte."""
    kept = one(
        risk.conn,
        "SELECT e.record, e.snapshot, s.state FROM trading.risk_evaluations e"
        " JOIN trading.risk_states s USING (evaluation_id) WHERE e.paper_account_id = %s",
        risk.paper,
    )
    for text in kept:
        check("R1", canonical(json.loads(text)) == text, f"other bytes: {text}")
