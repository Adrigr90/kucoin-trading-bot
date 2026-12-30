"""The two queries with which ``deploy/install/11_kraken.sh`` looks at the minutes of each recorder
(02 §7.11.6, steps 8 and 10), over tables made for the test with the columns of the real ones."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.db

INSTALL = Path(__file__).resolve().parents[2] / "deploy" / "install"
TABLES = ("candles", "universe_snapshots", "data_gaps")
MINUTE = timedelta(minutes=1)
SYMBOLS = [f"M{n:02d}" for n in range(20)]


class Minutes:
    """One transaction, so that ``now()`` does not move."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        for table in TABLES:
            conn.execute(
                f"CREATE TEMP TABLE {table} ON COMMIT DROP AS"  # type: ignore[arg-type]
                f" SELECT * FROM market.{table} WITH NO DATA"
            )
        row = conn.execute("SELECT date_trunc('minute', now())").fetchone()
        assert row is not None
        self.now: datetime = row[0]

    def ask(self, name: str, real: bool = False, **given: str) -> list[tuple[object, ...]]:
        text = (INSTALL / name).read_text(encoding="utf-8")
        for key, value in given.items():
            assert f":'{key}'" in text
            text = text.replace(f":'{key}'", f"'{value}'")
        if not real:
            text = text.replace("market.", "pg_temp.")
        rows = self.conn.execute(text).fetchall()  # type: ignore[arg-type]
        return [(datetime.fromisoformat(r[0]), *r[1:]) for r in rows]

    def candle(self, series: str, symbol: str, at: datetime, state: str) -> None:
        self.conn.execute(
            "INSERT INTO pg_temp.candles (series, market, symbol, open_time, state)"
            " VALUES (%s, 'FUTURES', %s, %s, %s)",
            (series, symbol, at, state),
        )

    def member(self, symbol: str, at: datetime, inside: bool) -> None:
        self.conn.execute(
            "INSERT INTO pg_temp.universe_snapshots (evaluated_at, market, symbol, in_universe)"
            " VALUES (%s, 'FUTURES', %s, %s)",
            (at, symbol, inside),
        )


@pytest.fixture
def minutes(connect: Callable[..., psycopg.Connection]) -> Iterator[Minutes]:
    with connect("postgres", autocommit=False) as conn:
        yield Minutes(conn)
        conn.rollback()


def _kraken(m: Minutes, first: datetime) -> list[tuple[object, ...]]:
    return m.ask("kraken_minutos.sql", desde=str(first))


def test_ten_minutes_in_a_row_with_every_contract_closed(minutes: Minutes) -> None:
    m = minutes
    last = m.now - 3 * MINUTE  # what is due: the later ones may not have been written yet
    first = last - 14 * MINUTE
    for symbol in SYMBOLS:
        m.member(symbol, m.now - timedelta(hours=30), symbol == "M00")  # an older universe
        m.member(symbol, m.now - timedelta(hours=1), True)
    m.member("OUT", m.now - timedelta(hours=1), False)
    for n in range(17):
        for symbol in SYMBOLS:
            state = "cerrada_cruzada" if n % 2 else "cerrada_rest"
            m.candle("last", symbol, first + n * MINUTE, state)
        m.candle("last", "OUT", first + n * MINUTE, "discrepante")
        m.candle("mark", "M00", first + n * MINUTE, "cerrada_propia")
    rows = _kraken(m, first - timedelta(seconds=20))
    assert [r[0] for r in rows] == [first + n * MINUTE for n in range(15)]
    assert {r[1:3] for r in rows} == {(20, 0)}
    assert [r[3] for r in rows] == [False] * 9 + [True] * 6


@pytest.mark.parametrize("what", ["without a candle", "discrepante", "nineteen contracts"])
def test_a_bad_minute_starts_the_count_again(minutes: Minutes, what: str) -> None:
    m = minutes
    last = m.now - 3 * MINUTE
    first = last - 11 * MINUTE
    symbols = SYMBOLS[:19] if what == "nineteen contracts" else SYMBOLS
    for symbol in symbols:
        m.member(symbol, m.now - timedelta(hours=1), True)
        for n in range(12):
            bad = n == 1 and symbol == "M07"
            if bad and what == "without a candle":
                continue
            wrong = bad and what == "discrepante"
            m.candle("last", symbol, first + n * MINUTE, "discrepante" if wrong else "cerrada_rest")
    rows = _kraken(m, first)
    # `desde` is in the first minute, which is not whole: it is not asked for
    assert rows[0][0] == first + MINUTE
    whole = [n for n, r in enumerate(rows) if r[3]]
    assert whole == ([] if what == "nineteen contracts" else [10])
    if what == "without a candle":
        assert rows[0][1:3] == (19, 0)
    elif what == "discrepante":
        assert rows[0][1:3] == (20, 1)


def test_without_a_universe_no_minute_is_good(minutes: Minutes) -> None:
    assert _kraken(minutes, minutes.now - timedelta(hours=1)) == []


def test_a_minute_that_kucoin_lost_is_one_without_its_marks(minutes: Minutes) -> None:
    m = minutes
    first = m.now - 20 * MINUTE
    last = m.now - 6 * MINUTE
    lost, half = first + 5 * MINUTE, first + 9 * MINUTE
    for n in range(20):
        at = first + n * MINUTE
        for symbol in SYMBOLS:
            m.candle(
                "index", symbol, at, "cerrada_propia"
            )  # it is asked for again: it says nothing
            if at != lost and not (at == half and symbol == "M03"):
                m.candle("mark", symbol, at, "cerrada_propia")
    for channel, start, seconds, cause in (
        ("mark-price", lost + timedelta(seconds=50), 9, "sin_pong"),
        ("mark-price", lost - timedelta(seconds=5), 6, "desconexion"),
        ("trade", half, 30, "proceso_detenido"),
        ("mark-price", half + MINUTE, 30, "rotacion_planificada"),  # from the next minute on
        ("mark-price", half - MINUTE, 60, "mensaje_invalido"),  # up to it
    ):
        m.conn.execute(
            "INSERT INTO pg_temp.data_gaps (market, channel, symbol, start_at, end_at, cause)"
            " VALUES ('FUTURES', %s, 'M03', %s, %s, %s)",
            (channel, start, start + timedelta(seconds=seconds), cause),
        )
    rows = m.ask("kucoin_minutos.sql", desde=str(first), hasta="now")
    assert rows == [(lost, 0, "desconexion sin_pong"), (half, 19, None)]
    assert m.ask("kucoin_minutos.sql", desde=str(first), hasta=str(lost + 6 * MINUTE)) == rows[:1]
    assert m.ask("kucoin_minutos.sql", desde=str(lost), hasta="now") == rows[1:]
    assert last >= half


def test_both_run_as_they_are_in_the_real_tables(minutes: Minutes) -> None:
    since = str(minutes.now - 10 * MINUTE)
    minutes.ask("kraken_minutos.sql", real=True, desde=since)
    minutes.ask("kucoin_minutos.sql", real=True, desde=since, hasta="now")
