"""The read-only queries of the risk calibration (02 §6.11.3) against the schema of the CI.

Each one runs in a READ ONLY transaction, as tools/calibracion/extraer.sh runs it, and gives its
header. The book query keeps only the books of effective validity and only the minutes of the
window; the one of the candles gives each minute once, with what the WebSocket saw of a
``discrepante`` and with the status of a minute without a candle (§6.11.13), as the calibration
reads it. On rows written and rolled back inside one transaction."""

from __future__ import annotations

import gzip
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path

import psycopg
import pytest

from tests.db.conftest import create_partitions
from tools.calibracion import grabador
from tools.calibracion.lector import Lector
from tools.calibracion.medidas import Dato, Discrepante, Silencio, Vela

ROOT = Path(__file__).resolve().parents[2]
QUERIES = ROOT / "tools" / "calibracion" / "sql"
DAY = "2026-12-05"

HEADERS = {
    "velas_last": "market,symbol,open_time,open,high,low,close,state,otras",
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


def _universe(conn: psycopg.Connection) -> None:
    """The last universe before C: CALXUSDTM is in it, and CALYUSDTM is not."""
    conn.execute(
        "INSERT INTO market.universe_snapshots (evaluated_at, market, symbol, rank,"
        " in_universe, l50_candidate, quote_volume_24h, criteria_version) VALUES"
        " (%s, 'FUTURES', 'CALXUSDTM', 1, true, false, 1, 'prueba'),"
        " (%s, 'FUTURES', 'CALYUSDTM', 2, false, false, 1, 'prueba')",
        (LAST_UNIVERSE, LAST_UNIVERSE),
    )


def _partitions(conn: psycopg.Connection) -> None:
    for day in (date(2026, 11, 19), date(2026, 12, 5), date(2026, 12, 20)):
        create_partitions(conn, day, day)


#: The evidence and the flow of the candles of each state, as the recorder writes them.
CANDLE = {
    "cerrada_cruzada": ("vela_cruzada_consistente", "S1"),
    "cerrada_rest": ("vela_rest_suficiente", "S2"),
    "discrepante": ("vela_cruzada_discrepante", "S1"),
}
MISSING = {
    "sin_operaciones_probable": ("ausencia_sin_trades_probable", "S1"),
    "hueco": ("ausencia_no_verificable", "S2"),
    "sin_explicar": ("ausencia_no_verificable", "S3"),
}


def _official(conn: psycopg.Connection, at: datetime, state: str, symbol: str) -> None:
    """The candle of a minute."""
    evidence, flow = CANDLE[state]
    seen = 1 if flow == "S1" else None
    conn.execute(
        "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
        " volume, turnover, ws_volume, ws_turnover, state, evidence, flow_channel, flow_state)"
        " VALUES ('last', 'FUTURES', %s, %s, 2, 3, 1, 2, 1, 1, %s, %s, %s, %s, 'trade', %s)",
        (symbol, at, seen, seen, state, evidence, flow),
    )


def _minute(conn: psycopg.Connection, at: datetime, state: str, symbol: str = "CALXUSDTM") -> None:
    """A minute of the recorder: its candle with the status ``datos``, or the status alone."""
    evidence, flow = (CANDLE | MISSING)[state]
    conn.execute(
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " VALUES ('FUTURES', %s, 'trade', %s, %s, 1, 0, 0, 0)",
        (symbol, at, flow),
    )
    if state in CANDLE:
        _official(conn, at, state, symbol)
    if state == "hueco":
        conn.execute(
            "INSERT INTO market.data_gaps (market, channel, symbol, start_at, end_at, cause)"
            " VALUES ('FUTURES', 'trade', %s, %s, %s, 'desconexion')",
            (symbol, at, at + timedelta(minutes=1)),
        )
    conn.execute(
        "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
        " flow_channel, flow_state, candle_series, gap_start)"
        " VALUES ('FUTURES', %s, %s, %s, %s, 'trade', %s, %s, %s)",
        (
            symbol,
            at,
            "datos" if state in CANDLE else state,
            state if state in CANDLE else evidence,
            flow,
            "last" if state in CANDLE else None,
            at if state == "hueco" else None,
        ),
    )


def _seen(
    conn: psycopg.Connection, at: datetime, prices: tuple[str, str, str], late: int = 0
) -> None:
    """A candle of the WebSocket of that minute: the one in time, or a late one, published some
    seconds after it."""
    high, low, close = prices
    published = at + timedelta(seconds=60 + late)
    if late:
        conn.execute(
            "INSERT INTO market.late_ws_candles (market, symbol, open_time, published_at, open,"
            " high, low, close, volume, turnover, received_at, latest)"
            " VALUES ('FUTURES', 'CALXUSDTM', %s, %s, %s, %s, %s, %s, 1, 1, %s, true)",
            (at, published, close, high, low, close, published),
        )
        return
    conn.execute(
        "INSERT INTO market.ws_candles (market, symbol, open_time, open, high, low, close, volume,"
        " turnover, published_at, traded)"
        " VALUES ('FUTURES', 'CALXUSDTM', %s, %s, %s, %s, %s, 1, 1, %s, true)",
        (at, close, high, low, close, published),
    )


def _candle(high: str, low: str, close: str) -> Vela:
    return Vela(Fraction(high), Fraction(low), Fraction(close))


def test_each_minute_comes_once_with_what_the_recorder_knows_of_it(
    connect: Callable[..., psycopg.Connection], tmp_path: Path
) -> None:
    minute = timedelta(minutes=1)
    in_time, late, later = ("3.5", "1", "2"), ("3", "0.5", "2.25"), ("4", "1", "2.0")
    official = _candle("3", "1", "2")
    expected: list[tuple[str, str, Dato]] = [
        ("cerrada_cruzada", "", official),
        # every candle that the WebSocket gave of it, in the order in which it published them
        (
            "discrepante",
            '"[[""3.5"", ""1"", ""2""], [""3"", ""0.5"", ""2.25""], [""4"", ""1"", ""2.0""]]"',
            Discrepante((official, _candle(*in_time), _candle(*late), _candle(*later))),
        ),
        (
            "discrepante",
            '"[[""3.5"", ""1"", ""2""]]"',
            Discrepante((official, _candle(*in_time))),
        ),
        ("discrepante", "", None),
        ("cerrada_rest", "", official),  # the one of the WebSocket says nothing here
        ("sin_operaciones_probable", "", Silencio("A")),
        ("hueco", "", None),
        ("sin_explicar", "", None),
        ("cerrada_cruzada", "", official),  # with a status that says that there is none
    ]
    silent = len(expected) - 1
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET TIME ZONE 'UTC'")  # as extraer.sh runs them
        _partitions(conn)
        _universe(conn)
        for i, (state, _, _) in enumerate(expected[:silent]):
            _minute(conn, AT + i * minute, state)
        _minute(conn, AT + silent * minute, "sin_operaciones_probable")
        _official(conn, AT + silent * minute, "cerrada_cruzada", "CALXUSDTM")
        for i in (1, 2, 4):
            _seen(conn, AT + i * minute, in_time)
        _seen(conn, AT + minute, later, late=20)
        _seen(conn, AT + minute, late, late=10)
        # neither the other series nor the other instruments
        conn.execute(
            "INSERT INTO market.candles (series, market, symbol, open_time, open, high, low, close,"
            " state, evidence, samples)"
            " VALUES ('index', 'FUTURES', 'CALXUSDTM', %s, 9, 9, 9, 9, 'cerrada_propia',"
            " 'reconstruida_classic', 60)",
            (AT + 5 * minute,),
        )
        _minute(conn, AT, "cerrada_cruzada", symbol="CALYUSDTM")
        _minute(conn, AT + minute, "sin_operaciones_probable", symbol="CALYUSDTM")
        # the two edges of the window, with a candle and without it
        edge, end = datetime(2026, 11, 19, 22, 10, tzinfo=UTC), datetime(2026, 12, 20, tzinfo=UTC)
        _minute(conn, edge - 2 * minute, "sin_operaciones_probable")
        _minute(conn, edge - minute, "cerrada_cruzada")
        _minute(conn, edge, "sin_operaciones_probable")
        _minute(conn, edge + minute, "cerrada_cruzada")
        _minute(conn, end, "cerrada_cruzada")
        _minute(conn, end + minute, "sin_operaciones_probable")

        def lines(day: str) -> list[str]:
            return _copy(conn, _statement("velas_last", day))

        of_day, first, last = lines(DAY), lines("2026-11-19"), lines("2026-12-20")
        conn.rollback()
    assert of_day[0] == HEADERS["velas_last"]
    assert of_day[1:] == [
        f"FUTURES,CALXUSDTM,2026-12-05 10:0{i}:00+00,"
        f"{'2,3,1,2' if state in CANDLE else ',,,'},{state},{others}"
        for i, (state, others, _) in enumerate(expected)
    ]
    assert [line.split(",")[2] for line in first[1:]] == [
        "2026-11-19 22:10:00+00",
        "2026-11-19 22:11:00+00",
    ]
    assert last[1:] == []
    # and what the base writes is what the calibration reads
    folder = tmp_path / "velas_last"
    folder.mkdir()
    (folder / f"{DAY}.csv.gz").write_bytes(gzip.compress(("\n".join(of_day) + "\n").encode()))
    key = ("FUTURES", "CALXUSDTM")
    datos = grabador.load_candles(tmp_path, Lector(), {}, {key})[key].datos
    start = (AT - grabador.WINDOW.inicio) // minute
    assert datos[start : start + len(expected)] == [dato for _, _, dato in expected]


def test_only_books_of_effective_validity_inside_the_window(
    connect: Callable[..., psycopg.Connection],
) -> None:
    """A late book that covers the slot of a minute's book removes that minute (§3.5); the
    minutes before 2026-11-19 22:10 and from C are never extracted; an instrument outside the
    last universe before C is not either."""
    with connect("postgres", autocommit=False) as conn:
        conn.execute("SET TIME ZONE 'UTC'")  # as extraer.sh runs them
        _partitions(conn)
        _universe(conn)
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
