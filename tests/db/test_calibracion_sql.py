"""The read-only queries of the risk calibration (02 §6.11.3) against the schema of the CI.

Each one runs in a READ ONLY transaction, as tools/calibracion/extraer.sh runs it, and gives its
header. The book query keeps only the books of effective validity and only the minutes of the
window, on rows written and rolled back inside one transaction."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from tests.db.conftest import create_partitions

ROOT = Path(__file__).resolve().parents[2]
QUERIES = ROOT / "tools" / "calibracion" / "sql"
DAY = "2026-12-05"

HEADERS = {
    "velas_last": "market,symbol,open_time,open,high,low,close,state",
    "velas_mark": "market,symbol,open_time,close,state",
    "libros": "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks",
    "canales": "market,symbol,depth,intervalos",
    "universo": "evaluated_at,market,symbol,rank,in_universe,l50_candidate",
    "metadatos": "market,symbol,observed_at,tick_size,quantity_step,multiplier,first_open_date",
}


def _path(name: str) -> Path:
    found = sorted(QUERIES.glob(f"*/{name}.sql"))
    assert len(found) == 1, name
    return found[0]


def _statement(name: str, day: str = DAY) -> str:
    text = _path(name).read_text(encoding="utf-8")
    lines = [
        line
        for line in text.replace(":'dia'", f"'{day}'").splitlines()
        if not line.startswith("--")
    ]
    return "\n".join(lines).rstrip().rstrip(";")


def _copy(conn: psycopg.Connection, statement: str) -> list[str]:
    with conn.cursor() as cursor, cursor.copy(statement) as copy:
        output = b"".join(bytes(block) for block in copy)
    return output.decode("utf-8").splitlines()


def test_every_query_has_its_expected_header() -> None:
    assert sorted(p.stem for p in QUERIES.glob("*/*.sql")) == sorted(HEADERS)


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_the_query_runs_read_only_on_the_schema(
    connect: Callable[..., psycopg.Connection], name: str
) -> None:
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SET TIME ZONE 'UTC'")  # as extraer.sh runs them
        lines = _copy(conn, _statement(name))
        conn.rollback()
    assert lines[0] == HEADERS[name]


AT = datetime(2026, 12, 5, 10, tzinfo=UTC)
LAST_UNIVERSE = datetime(2026, 12, 19, 23, 59, 30, tzinfo=UTC)


def _slot(conn: psycopg.Connection, symbol: str, slot: datetime, sequence: int) -> None:
    conn.execute(
        "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
        " sequence, snapshot_age_ms) VALUES ('FUTURES', %s, 5, %s, 'valida', %s, 1)",
        (symbol, slot, sequence),
    )


def _book(conn: psycopg.Connection, symbol: str, minute: datetime, sequence: int) -> None:
    slot = minute + timedelta(seconds=50)
    _slot(conn, symbol, slot, sequence)
    conn.execute(
        "INSERT INTO market.depth_snapshots (market, symbol, depth, minute_start, slot_start,"
        " sequence, published_at, received_at, bids, asks) VALUES ('FUTURES', %s, 5, %s, %s,"
        ' %s, %s, %s, \'[["1", "1"]]\', \'[["2", "1"]]\')',
        (symbol, minute, slot, sequence, slot, slot),
    )


def test_only_books_of_effective_validity_inside_the_window(
    connect: Callable[..., psycopg.Connection],
) -> None:
    """A late book that covers the slot of a minute's book removes that minute (§3.5); the
    minutes before 2026-11-19 22:10 and from C are never extracted; an instrument outside the
    last universe before C is not either."""
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET TIME ZONE 'UTC'")  # as extraer.sh runs them
        for first, last in (
            (date(2026, 11, 19), date(2026, 11, 19)),
            (date(2026, 12, 5), date(2026, 12, 5)),
            (date(2026, 12, 20), date(2026, 12, 20)),
        ):
            create_partitions(conn, first, last)
        conn.execute(
            "INSERT INTO market.universe_snapshots (evaluated_at, market, symbol, rank,"
            " in_universe, l50_candidate, quote_volume_24h, criteria_version) VALUES"
            " (%s, 'FUTURES', 'CALXUSDTM', 1, true, false, 1, 'prueba'),"
            " (%s, 'FUTURES', 'CALYUSDTM', 2, false, false, 1, 'prueba')",
            (LAST_UNIVERSE, LAST_UNIVERSE),
        )
        _book(conn, "CALXUSDTM", AT, 5)
        _book(conn, "CALXUSDTM", AT + timedelta(minutes=1), 6)
        late_slot = AT + timedelta(minutes=1, seconds=50)
        conn.execute(
            "INSERT INTO market.depth_late_books (market, symbol, depth, slot_start,"
            " first_slot_start, last_slot_start, sequence, published_at, received_at)"
            " VALUES ('FUTURES', 'CALXUSDTM', 5, %s, %s, %s, 7, %s, %s)",
            (late_slot, late_slot, late_slot, late_slot, late_slot + timedelta(seconds=20)),
        )
        _book(conn, "CALYUSDTM", AT, 8)
        edge = datetime(2026, 11, 19, 22, 10, tzinfo=UTC)
        _book(conn, "CALXUSDTM", edge - timedelta(minutes=1), 9)
        _book(conn, "CALXUSDTM", edge, 10)
        _book(conn, "CALXUSDTM", datetime(2026, 12, 20, tzinfo=UTC), 11)

        def minutes(day: str) -> list[str]:
            rows = _copy(conn, _statement("libros", day))[1:]
            return [
                row.split(",")[3] for row in rows if row.split(",")[1] in ("CALXUSDTM", "CALYUSDTM")
            ]

        assert minutes("2026-12-05") == ["2026-12-05 10:00:00+00"]
        assert minutes("2026-11-19") == ["2026-11-19 22:10:00+00"]
        assert minutes("2026-12-20") == []
        channels = [r for r in _copy(conn, _statement("canales", "2026-12-05"))[1:] if "CAL" in r]
        assert channels == ["FUTURES,CALXUSDTM,5,2"]
        conn.rollback()
