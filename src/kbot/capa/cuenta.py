"""The standard transaction of §7.5.2: the account taken, its instant, and the retries.

``en_cuenta`` opens a ``READ COMMITTED`` transaction, takes the account with
``trading.lock_account`` and gives the work that connection and the instant ``at``, read after
the two locks. A deadlock or a serialization failure repeats **the whole transaction**, with
another ``at``: the work reads its snapshot again and never reuses the previous one."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import datetime
from typing import Final, Literal

import psycopg
from psycopg.pq import TransactionStatus

Clase = Literal["riesgo", "broker", "barrido", "watchdog", "propietario"]
type Trabajo[T] = Callable[[psycopg.Connection, datetime], T]

INTENTOS: Final = 5
BASE_S: Final = 0.05
TOPE_S: Final = 2.0
LOCK_TIMEOUT: Final = "5s"


class CuentaOcupada(Exception):
    """The lock did not come in ``LOCK_TIMEOUT``: the operation waits for the next pass."""


class SinAcuerdo(Exception):
    """``INTENTOS`` transactions in a row failed for concurrency: nothing is approved."""


def espera(intento: int, azar: Callable[[], float] = random.random) -> float:
    """The seconds before the attempt after ``intento`` (from 1): exponential with full jitter."""
    return min(TOPE_S, BASE_S * 2.0 ** (intento - 1)) * azar()


def en_cuenta[T](
    conn: psycopg.Connection,
    cuenta: int,
    clase: Clase,
    trabajo: Trabajo[T],
    *,
    azar: Callable[[], float] = random.random,
    dormir: Callable[[float], None] = time.sleep,
) -> T:
    """What ``trabajo`` returns, once its transaction is committed."""
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise ValueError("en_cuenta opens its own transaction: an idle autocommit connection")
    for intento in range(1, INTENTOS + 1):
        try:
            with conn.transaction():
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                conn.execute("SET LOCAL TimeZone = 'UTC'")
                row = conn.execute("SELECT trading.lock_account(%s, %s)", (cuenta, clase))
                (at,) = row.fetchone() or (None,)
                if at is None:
                    raise RuntimeError("trading.lock_account gave no instant")
                done = trabajo(conn, at)
            return done
        except psycopg.errors.LockNotAvailable as error:
            raise CuentaOcupada(f"account {cuenta}: {error}") from error
        except (psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure) as error:
            if intento == INTENTOS:
                raise SinAcuerdo(f"account {cuenta}: {INTENTOS} attempts: {error}") from error
            dormir(espera(intento, azar))
    raise AssertionError("unreachable")
