"""The layer in Python against the base of ``0009`` (02 §7.5.2 and §7.5.9; F5-E5b): the standard
transaction with its retries and the parameter set in force, in the PostgreSQL of the CI."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.cuenta import CuentaOcupada, en_cuenta
from kbot.capa.parametros import Irrecuperable, vigente
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_alimento import in_thread
from tests.db.test_resultados import accepted, check
from tests.db.test_riesgo_db import RECORD, Risk, locked, opened, state_text
from tests.unit.capa.test_parametros import Carpeta

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
BLOCKED = (
    "SELECT EXISTS (SELECT 1 FROM pg_locks l"
    " WHERE NOT l.granted AND pg_backend_pid() = ANY(pg_blocking_pids(l.pid)))"
)


def test_the_work_runs_with_the_account_taken_and_is_committed(
    admin: psycopg.Connection, connect: Connect
) -> None:
    paper = opened(admin)

    def work(conn: psycopg.Connection, at: datetime) -> tuple[Any, ...]:
        row = conn.execute(
            "SELECT current_setting('kbot.lock', true), current_setting('transaction_isolation'),"
            " current_setting('lock_timeout'), transaction_timestamp() <= %s",
            (at,),
        ).fetchone()
        assert row is not None
        return row

    with connect("kbot_risk") as conn:
        lock, isolation, timeout, after = accepted(
            "R8", "the work", lambda: en_cuenta(conn, paper, "riesgo", work)
        )
        check("R8", (lock or "").startswith(f"{paper}|riesgo|"), f"another lock: {lock}")
        check("R8", (isolation, timeout, after) == ("read committed", "5s", True), "another form")
        idle = conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        check("R8", idle, "the transaction stays open")


def test_a_deadlock_repeats_the_whole_transaction(
    admin: psycopg.Connection, connect: Connect
) -> None:
    """Two sessions take the same two locks in the opposite order, once."""
    paper = opened(admin)
    both = threading.Barrier(2, timeout=20)
    instants: list[datetime] = []
    key = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"

    def crossed(conn: psycopg.Connection, at: datetime) -> int:
        instants.append(at)
        conn.execute("SET LOCAL lock_timeout = 0")
        if len(instants) == 1:
            conn.execute("SET LOCAL deadlock_timeout = '10ms'")  # this one is the victim
            both.wait()
            limit = time.monotonic() + 20  # it is only looked for once: the other waits before
            while not conn.execute(BLOCKED).fetchone()[0]:  # type: ignore[index]
                check("R8", time.monotonic() < limit, "the other session does not wait")
                time.sleep(0.02)
        conn.execute(key, (f"capa-{paper}",))
        return len(instants)

    def other() -> None:
        with connect("postgres") as conn, conn.transaction():
            conn.execute("SET LOCAL deadlock_timeout = '60s'")
            conn.execute(key, (f"capa-{paper}",))
            both.wait()
            conn.execute(
                "SELECT 1 FROM trading.paper_accounts WHERE paper_account_id = %s FOR UPDATE",
                (paper,),
            )

    thread, out = in_thread(other)
    with connect("postgres") as conn:
        attempts = en_cuenta(conn, paper, "riesgo", crossed)
    thread.join(20)
    check("R8", "error" not in out, f"the other session fails: {out}")
    check("R8", attempts == 2 and instants[1] > instants[0], f"the attempts: {instants}")


def test_a_busy_account_waits_for_the_next_pass(
    admin: psycopg.Connection, connect: Connect
) -> None:
    paper = opened(admin)
    with locked(admin, paper), connect("kbot_risk") as conn, pytest.raises(CuentaOcupada):
        en_cuenta(conn, paper, "riesgo", lambda *_: pytest.fail("it ran without the account"))


def test_the_set_in_force_comes_whole_from_the_base(
    admin: psycopg.Connection, connect: Connect, tmp_path: Path
) -> None:
    """Adopted by an evaluation; read again without any file but the list of approvals."""
    carpeta = Carpeta(tmp_path)
    service = Risk(admin)
    proposed = carpeta.propose()

    def adopt(conn: psycopg.Connection, at: datetime) -> None:
        data = service.request(
            at, origin="cuenta_nueva", text=state_text(0), parameter_set=proposed.solicitud()
        )
        conn.execute(RECORD, (service.paper, Jsonb(data)))

    with connect("kbot_risk") as conn:
        check("R13", vigente(conn, service.paper, carpeta.approved) is None, "a set from nowhere")
        en_cuenta(conn, service.paper, "riesgo", adopt)
        for path in (carpeta.set, carpeta.record, *carpeta.capture.iterdir()):
            path.unlink()
        found = vigente(conn, service.paper, carpeta.approved)
        check("R13", found == proposed, f"another set: {found}")
        carpeta.approved.write_text('{"aprobados": []}', encoding="utf-8")
        with pytest.raises(Irrecuperable):
            vigente(conn, service.paper, carpeta.approved)
