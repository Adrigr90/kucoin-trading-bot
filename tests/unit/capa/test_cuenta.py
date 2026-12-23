"""The retries of the standard transaction (02 §7.5.2), with a connection of the test."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from kbot.capa.cuenta import INTENTOS, CuentaOcupada, SinAcuerdo, en_cuenta, espera

pytestmark = pytest.mark.regla("R8")

T0 = datetime(2026, 12, 23, tzinfo=UTC)


class Falsa:
    """A connection whose ``lock_account`` gives a later instant each time, or an error."""

    def __init__(self, *errors: Exception, status: Any = TransactionStatus.IDLE) -> None:
        self.autocommit = True
        self.info = SimpleNamespace(transaction_status=status)
        self.errors = list(errors)
        self.locks = 0

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, sql: str, args: Any = None) -> Any:
        if "lock_account" not in sql:
            return None
        self.locks += 1
        if self.errors:
            raise self.errors.pop(0)
        at = T0 + timedelta(seconds=self.locks)
        return SimpleNamespace(fetchone=lambda: (at,))


def hecho(conn: Falsa, work: Any, **changes: Any) -> Any:
    """What ``en_cuenta`` gives: an error of concurrency never comes out of it."""
    try:
        return en_cuenta(conn, 1, "riesgo", work, **changes)  # type: ignore[arg-type]
    except psycopg.OperationalError as error:
        pytest.fail(f"it came out: {error!r}")


def test_the_wait_grows_and_stops_at_two_seconds() -> None:
    assert [espera(n, lambda: 1.0) for n in (1, 2, 3, 4)] == [0.05, 0.1, 0.2, 0.4]
    assert espera(30, lambda: 1.0) == 2.0
    assert espera(3, lambda: 0.0) == 0.0


@pytest.mark.parametrize(
    "error", [psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure]
)
def test_a_retry_is_the_whole_work_with_another_instant(error: type[Exception]) -> None:
    conn, seen, slept = Falsa(), [], []

    def work(_: Any, at: datetime) -> str:
        seen.append(at)
        if len(seen) < 3:
            raise error("other")
        return "hecho"

    done = hecho(conn, work, azar=lambda: 1.0, dormir=slept.append)
    assert done == "hecho"
    assert seen == [T0 + timedelta(seconds=n) for n in (1, 2, 3)]
    assert slept == [0.05, 0.1]


def test_after_the_last_attempt_nothing_is_done() -> None:
    conn = Falsa(*(psycopg.errors.DeadlockDetected("d") for _ in range(9)))
    slept: list[float] = []
    with pytest.raises(SinAcuerdo):
        en_cuenta(conn, 1, "riesgo", lambda *_: 1, azar=lambda: 1.0, dormir=slept.append)  # type: ignore[arg-type]
    assert conn.locks == INTENTOS == 5 and len(slept) == 4


def test_a_busy_account_and_any_other_error_are_not_repeated() -> None:
    conn = Falsa(psycopg.errors.LockNotAvailable("l"))
    with pytest.raises(CuentaOcupada):
        en_cuenta(conn, 1, "riesgo", lambda *_: 1, dormir=pytest.fail)  # type: ignore[arg-type]
    other = Falsa(psycopg.errors.RaiseException("R"))
    with pytest.raises(psycopg.errors.RaiseException):
        en_cuenta(other, 1, "riesgo", lambda *_: 1, dormir=pytest.fail)  # type: ignore[arg-type]
    assert (conn.locks, other.locks) == (1, 1)


def test_it_never_runs_inside_another_transaction() -> None:
    inside = Falsa(status=TransactionStatus.INTRANS)
    manual = Falsa()
    manual.autocommit = False
    for conn in (inside, manual):
        with pytest.raises(ValueError, match="its own transaction"):
            en_cuenta(conn, 1, "riesgo", lambda *_: 1)  # type: ignore[arg-type]
