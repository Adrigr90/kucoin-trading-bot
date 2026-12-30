"""The simulated clock of a disposable base (02 §7.8.6, «Un solo reloj»), in the PostgreSQL 18 of
the CI.

Rules, as "RJn | what failed":
  RJ1 the three hours are still three: those of PostgreSQL, translated by the pair in force;
  RJ2 an hour read later is never before, and one half written, or of nobody, is not read;
  RJ3 the base has the approved functions with the clock before their path, and nothing else;
  RJ4 whatever reads the real clock is found, wherever it is;
  RJ5 it is only for a base made here, and without an account;
  RJ6 what the product writes by default has the simulated hour.
"""

from __future__ import annotations

import random
import time
from bisect import bisect_right
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from threading import Thread

import psycopg
import pytest
from psycopg import errors

from tests.db.simulada import REPO, base, carpeta, direccion
from tests.db.test_resultados import call, check
from tools.reproduccion.reloj import (
    CON_EL_DIA,
    RelojBase,
    RelojError,
    particiones,
    preparar,
    problemas,
)

pytestmark = pytest.mark.db

DAY = datetime(2025, 3, 4, tzinfo=UTC)
S = timedelta(seconds=1)
SIMULADA = "SELECT reproduccion.simulada(timestamptz 'epoch' + %s * interval '1 microsecond')"
LIMITS = """
INSERT INTO config.risk_limits (version, initial_capital_usdt, max_risk_per_trade_pct,
    max_daily_loss_pct, max_futures_leverage, max_drawdown_pct, stop_loss_required,
    futures_margin_mode, averaging_down_forbidden, limits_hash)
VALUES (99, 10000, 1, 1, 1, 1, true, 'isolated', true, repeat('0', 64)) RETURNING created_at
"""
HOURS = "SELECT now(), transaction_timestamp(), statement_timestamp(), clock_timestamp()"


@pytest.fixture(scope="module")
def clock(connect: Callable[..., psycopg.Connection], pghost: str) -> Iterator[RelojBase]:
    with base(connect, pghost, "reloj", DAY) as made:
        yield made


@pytest.fixture
def other(
    clock: RelojBase, connect: Callable[..., psycopg.Connection]
) -> Iterator[psycopg.Connection]:
    """Another session of that base, opened after its path was changed."""
    with connect("postgres", dbname=clock.conn.info.dbname, autocommit=False) as conn:
        yield conn
        conn.rollback()


@pytest.mark.parametrize("level", ["READ COMMITTED", "REPEATABLE READ"])
def test_the_three_hours(clock: RelojBase, other: psycopg.Connection, level: str) -> None:
    clock.adelanta(S)
    began = clock.ahora
    other.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
    check("RJ1", other.execute(HOURS).fetchone() == (began,) * 4, "it does not begin at once")
    for _ in range(3):
        at = clock.adelanta(S)
        got = other.execute(HOURS).fetchone()
        check("RJ1", got == (began, began, at, at), f"{level}, at {at}: {got}")
    other.rollback()
    check("RJ1", other.execute(HOURS).fetchone() == (clock.ahora,) * 4, "of the one before")


def test_the_hour_moves_inside_a_statement(clock: RelojBase, other: psycopg.Connection) -> None:
    """As that of PostgreSQL: who waited for a lock reads, after it, a later hour."""
    began, got = clock.adelanta(S), []
    query = "SELECT statement_timestamp(), pg_advisory_xact_lock(7)::text, clock_timestamp()"
    waits = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
    clock.conn.execute("SELECT pg_advisory_lock(7)")
    try:
        reader = Thread(target=lambda: got.append(other.execute(query).fetchone()))
        reader.start()
        until = time.monotonic() + 20
        while not call(clock.conn, waits) and time.monotonic() < until:
            time.sleep(0.01)
        later = clock.adelanta(S)
    finally:
        clock.conn.execute("SELECT pg_advisory_unlock_all()")
    reader.join(20)
    check("RJ1", [(x[0], x[2]) for x in got] == [(began, later)], f"{got}")


@pytest.mark.parametrize("seed", range(6))
def test_any_instant_has_the_hour_in_force(clock: RelojBase, seed: int) -> None:
    """Against another way to find it, with hours of every size and whatever instant."""
    rng = random.Random(seed)
    pairs = []
    for _ in range(rng.choice([1, 7, 9, 70, 700])):
        clock.adelanta(timedelta(microseconds=rng.choice([1, 40, 10**6, rng.randrange(1, 10**9)])))
        pairs.append((clock.ultima, clock.ahora))
        if rng.random() < 0.05:  # one with another digest
            clock.archivo.write(b"9" * 42 + b"\n")
    reals = [real for real, _ in pairs]
    asked = [*rng.sample(reals, min(len(reals), 30)), reals[0], reals[-1] + 10**9]
    asked += [rng.randrange(reals[0], reals[-1] + 2) for _ in range(30)]
    for real in asked:
        want = pairs[bisect_right(reals, real) - 1][1]
        got = call(clock.conn, SIMULADA, real)
        check("RJ2", got == want, f"at {real}: {got} and not {want}")


def test_what_is_not_a_pair_is_not_read(clock: RelojBase, other: psycopg.Connection) -> None:
    """One that is being written, however much of it there is, and one with another digest."""
    at, size = clock.adelanta(S), clock.ruta.stat().st_size
    whole = f"{clock.ultima + 1:016d} {0:016d} 00000000\n"
    for much in range(1, len(whole) + 1):
        clock.archivo.write(whole[:much].encode())
        got = call(other, "SELECT clock_timestamp()")
        clock.archivo.truncate(size)
        check("RJ2", got == at, f"it read {whole[:much]!r}: {got}")


def test_it_does_not_go_back(clock: RelojBase, other: psycopg.Connection) -> None:
    at = clock.adelanta(S)
    with pytest.raises(RelojError, match="no vuelve atrás"):
        clock.pon(at - timedelta(microseconds=1))
    check("RJ2", call(other, "SELECT clock_timestamp()") == at, "it went back")
    other.rollback()
    clock.fija(DAY + S)  # what the repeater asks for, with no transaction open
    check("RJ2", other.execute(HOURS).fetchone() == (DAY + S,) * 4, "it was not taken back")
    clock.pon(at)
    other.rollback()
    with pytest.raises(errors.RaiseException, match="before its first pair"):
        call(other, SIMULADA, 1)


def test_the_base_of_the_product_reads_no_other(clock: RelojBase) -> None:
    check("RJ3", problemas(clock.conn, REPO) == [], f"{problemas(clock.conn, REPO)}")


READS = [
    ("defecto de", "ALTER TABLE ops.sessions ALTER started_at SET DEFAULT pg_catalog.now()"),
    ("defecto de", "ALTER TABLE ops.sessions ALTER started_at SET DEFAULT CURRENT_TIMESTAMP"),
    ("defecto de", "ALTER TABLE ops.sessions ALTER started_at SET DEFAULT LOCALTIMESTAMP(3)"),
    ("defecto de", "ALTER TABLE ops.sessions ALTER run_id SET DEFAULT timeofday()"),
    ("restricción", "ALTER TABLE ops.sessions ADD CHECK (started_at < CURRENT_DATE + 9999)"),
    ("regla de", "CREATE VIEW ops.vista AS SELECT pg_catalog.clock_timestamp() AS h"),
    ("regla de", "CREATE RULE r AS ON DELETE TO ops.sessions WHERE CURRENT_DATE > '2020-01-01'"
                 " DO INSTEAD NOTHING"),
    ("disparador", "CREATE TRIGGER t BEFORE INSERT ON ops.sessions FOR EACH ROW"
                   " WHEN (NEW.started_at > pg_catalog.statement_timestamp())"
                   " EXECUTE FUNCTION suppress_redundant_updates_trigger()"),
    ("ops.f()", "CREATE FUNCTION ops.f() RETURNS date LANGUAGE sql AS 'SELECT current_date'"),
    ("ops.f()", "CREATE FUNCTION ops.f() RETURNS timestamptz LANGUAGE sql"
                " AS 'SELECT PG_CATALOG.\"now\"()'"),
    ("ops.f()", "CREATE FUNCTION ops.f() RETURNS int LANGUAGE plpgsql AS $$DECLARE v date;"
                " BEGIN IF true THEN v := CAST(' NOW ' AS date); END IF; RETURN 1; END$$"),
    ("ops.f()", "CREATE FUNCTION ops.f() RETURNS int LANGUAGE plpgsql AS $$BEGIN"
                " FOR i IN 1..2 LOOP PERFORM Pg_Catalog.Clock_Timestamp(); END LOOP;"
                " RETURN 1; END$$"),
]  # fmt: skip


@pytest.mark.parametrize("where, query", READS, ids=[str(i) for i in range(len(READS))])
def test_what_reads_the_real_clock_is_found(
    clock: RelojBase, other: psycopg.Connection, where: str, query: str
) -> None:
    other.execute(query)
    found = problemas(other, REPO)
    check("RJ4", len(found) == 1 and found[0].startswith(where), f"{query}: {found}")


CHANGES = [
    ("sin el reloj delante",
     "ALTER FUNCTION trading.lock_account(int8, text) SET search_path = pg_catalog"),
    ("no es la aprobada", "ALTER FUNCTION trading.lock_account(int8, text) SET work_mem = '8MB'"),
    ("no es la aprobada", "ALTER FUNCTION trading.lock_account(int8, text) SECURITY INVOKER"),
    ("no es la aprobada", "DROP FUNCTION trading.lock_account(int8, text) CASCADE"),
    ("no es la aprobada", "CREATE FUNCTION ops.f() RETURNS int LANGUAGE sql SECURITY DEFINER"
                          " SET search_path = reproduccion, pg_catalog, pg_temp AS 'SELECT 1'"),
]  # fmt: skip


@pytest.mark.parametrize("why, query", CHANGES, ids=[str(i) for i in range(len(CHANGES))])
def test_another_function_is_found(other: psycopg.Connection, why: str, query: str) -> None:
    other.execute(query)
    found = problemas(other, REPO)
    check("RJ3", bool(found) and why in found[0], f"{query}: {found}")


def test_only_a_base_made_here(
    clock: RelojBase, connect: Callable[..., psycopg.Connection], pghost: str
) -> None:
    def refused(conn: psycopg.Connection, why: str) -> None:
        url = direccion(pghost, conn.info.dbname)
        with carpeta() as folder, pytest.raises(RelojError, match=why):
            preparar(conn, folder / "horas", url, REPO, DAY)

    with connect("postgres") as product:
        refused(product, "no lleva la marca")
        check("RJ5", call(product, "SELECT to_regnamespace('reproduccion')") is None, "touched")
    particiones(clock.conn)
    call(clock.conn, "SELECT trading.open_account('una', 10000)")
    refused(clock.conn, "ya tiene una cuenta")


def test_what_is_written_by_default(clock: RelojBase, other: psycopg.Connection) -> None:
    """The limits, whose hour nobody gives: those of the migration, and other ones now. And the
    days are those of the clock."""
    at = clock.adelanta(S)
    first = call(other, "SELECT created_at FROM config.risk_limits WHERE version = 1")
    check("RJ6", first == DAY, f"the migrations ran at {first}")
    check("RJ6", call(other, LIMITS) == at, "a row of now")
    particiones(clock.conn)
    days = "SELECT to_regclass('market.feed_trades_p' || to_char(%s::date, 'YYYYMMDD'))::text"
    check("RJ6", call(other, days, at.date()) is not None, "without the partitions of its day")


def test_the_day_of_the_machine_is_of_nobody(clock: RelojBase) -> None:
    """Those that read it cannot be called, and nothing of the chain names them."""
    callers = """
        SELECT p.oid::regprocedure::text, a.grantee::regrole::text
        FROM pg_proc p, aclexplode(p.proacl) a
        WHERE p.oid = ANY(%s::regprocedure[]) AND a.grantee <> p.proowner
    """
    found = clock.conn.execute(callers, (list(CON_EL_DIA),)).fetchall()
    check("RJ4", found == [], f"somebody may call them: {found}")
    names = "|".join(s.split("(")[0].split(".")[1] for s in CON_EL_DIA)
    inside = """
        SELECT p.oid::regprocedure::text FROM pg_proc p
        JOIN reproduccion.producto n ON n.oid = p.pronamespace
        WHERE p.prosrc ~ %s AND p.oid <> ALL(%s::regprocedure[])
    """
    found = clock.conn.execute(inside, (rf"\m({names})\M", list(CON_EL_DIA))).fetchall()
    check("RJ4", found == [], f"they are called by {found}")
