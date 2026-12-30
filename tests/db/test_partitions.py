"""Partitions by UTC day and their SECURITY DEFINER functions (02 §3.9, stage E3).

Migration 0003 rebuilds twelve market tables partitioned by UTC day. kbot_archive prepares
and seals partitions only through market.prepare_partitions() and market.seal_day(date).
Since E4c-4b (migration 0005) only kbot_retire retires, through market.retire_day(date,
uuid), with the generation it checked: eligible, with its proof and its external copy
current (02 §13.1, point 4).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import errors, sql

from kbot.market import store
from kbot.market.depth import LateBook
from kbot.market.last_candles import LateTrade
from tools.grant_policy import RETIRE_DAY

pytestmark = pytest.mark.db

# The partition functions in the database since E4c-4b.
PARTITION_FUNCTIONS = ("market.prepare_partitions()", "market.seal_day(date)", RETIRE_DAY)

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]

KEYS = {
    "data_quality_minute": "minute_start",
    "candles": "open_time",
    "ws_candles": "open_time",
    "exhausted_index_rebuilds": "minute_start",
    "minute_status": "minute_start",
    "depth_slot_status": "slot_start",
    "depth_metrics": "slot_start",
    "depth_snapshots": "minute_start",
    "depth_late_books": "first_slot_start",
    "trading_seen_late": "minute_start",
    "late_ws_candles": "open_time",
    "late_ws_repeats": "open_time",
}
VERSIONS = Path(__file__).resolve().parents[2] / "migrations" / "versions"
SYMBOL = "ARCH-USDT"


def partition(table: str, day: date) -> str:
    return f"{table}_p{day:%Y%m%d}"


def exists(conn: psycopg.Connection, relation: str) -> bool:
    row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"market.{relation}",)).fetchone()
    return bool(row and row[0])


def utc_today(conn: psycopg.Connection) -> date:
    row = conn.execute("SELECT (now() AT TIME ZONE 'UTC')::date").fetchone()
    assert row is not None
    return row[0]


def slot(conn: psycopg.Connection, at: datetime, symbol: str = SYMBOL) -> None:
    conn.execute(
        "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state)"
        " VALUES ('SPOT', %s, 5, %s, 'no_recibida')",
        (symbol, at),
    )


def midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def archive_day(connect: Connect, day: date, wrong: dict[str, int] | None = None) -> uuid.UUID:
    """Seal ``day`` and publish a generation eligible to leave the backups, whose files
    hold the rows of each partition, or those of ``wrong`` where given: verificado_fuera,
    with its external copy current and made eligible with its proof (E4c-4b)."""
    generation = uuid.uuid4()
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (day,))
        archive.execute(
            "INSERT INTO market.archive_generations (generation_id, day, schema_version,"
            " format_version, snapshot_at) VALUES (%s, %s, '0003', '1', now())",
            (generation, day),
        )
        for table, key in KEYS.items():
            counted = archive.execute(
                sql.SQL("SELECT count(*) FROM market.{} WHERE {} >= %s AND {} < %s").format(
                    sql.Identifier(table), sql.Identifier(key), sql.Identifier(key)
                ),
                (midnight(day), midnight(day) + timedelta(days=1)),
            ).fetchone()
            rows = (wrong or {}).get(table, counted[0] if counted else 0)
            archive.execute(
                "INSERT INTO market.archive_files (generation_id, day, table_name, path,"
                " sha256, fingerprint, row_count, bytes) VALUES (%s, %s, %s, %s, %s, %s, %s, 1)",
                (
                    generation,
                    day,
                    table,
                    f"market/{day}/g/{table}.parquet",
                    "0" * 64,
                    "0" * 64,
                    rows,
                ),
            )
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera')",
            (generation,),
        )
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, true, 1)",
            (generation,),
        )
        made = archive.execute(
            "SELECT market.make_eligible(%s, %s, %s)",
            (generation, f"restauracion-{day}.json", "a" * 64),
        )
        assert made.fetchone() == (1,)
    return generation


def retire(connect: Connect, day: date, generation: uuid.UUID) -> tuple[int, ...] | None:
    with connect("kbot_retire") as retirer:
        return retirer.execute("SELECT market.retire_day(%s, %s)", (day, generation)).fetchone()


# The volume of the feed (0008, 02 §7.3.7): partitioned by day too, pruned on its own.
FEED_KEYS = {
    "feed_trades": "recibido",
    "feed_marks": "recibido",
    "feed_books": "segundo",
    "feed_proofs": "segundo",
    "feed_turns": "at",
}


def test_the_twelve_tables_and_the_feed_are_partitioned_by_range_of_their_time(
    admin: psycopg.Connection,
) -> None:
    rows = admin.execute(
        "SELECT c.relname, pg_get_partkeydef(c.oid) FROM pg_partitioned_table p"
        " JOIN pg_class c ON c.oid = p.partrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'market'"
    ).fetchall()
    expected = {**KEYS, **FEED_KEYS}
    assert dict(rows) == {table: f"RANGE ({key})" for table, key in expected.items()}


def test_prepare_keeps_the_recovery_range_in_utc_from_any_session(
    connect: Connect, admin: psycopg.Connection, recovery_range: None
) -> None:
    """[today - 30, today + 14] in UTC, owned by kbot_owner, the same from sessions in
    Madrid and New York; a second call creates nothing (review of the E3 design)."""
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.prepare_partitions()")
        for zone in ("Europe/Madrid", "America/New_York"):
            archive.execute(sql.SQL("SET TimeZone = {}").format(sql.Literal(zone)))
            assert archive.execute("SELECT market.prepare_partitions()").fetchone() == (0,)
    admin.execute("SET TimeZone = 'UTC'")
    today = utc_today(admin)
    expected = {}
    for offset in range(-30, 15):
        day = today + timedelta(days=offset)
        bounds = (
            f"FOR VALUES FROM ('{day:%Y-%m-%d} 00:00:00+00')"
            f" TO ('{day + timedelta(days=1):%Y-%m-%d} 00:00:00+00')"
        )
        for table in KEYS:
            expected[partition(table, day)] = (table, bounds, "kbot_owner")
    rows = admin.execute(
        "SELECT c.relname, p.relname, pg_get_expr(c.relpartbound, c.oid),"
        " pg_get_userbyid(c.relowner) FROM pg_inherits i"
        " JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent"
        " WHERE c.relname = ANY(%s)",
        (list(expected),),
    ).fetchall()
    assert {child: (parent, bounds, owner) for child, parent, bounds, owner in rows} == expected


def test_a_table_in_the_place_of_a_partition_stops_prepare(
    connect: Connect, admin: psycopg.Connection, recovery_range: None
) -> None:
    """The catalog check: a relation with an expected name that is not that day's partition
    of its table stops the function instead of being taken for it."""
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.prepare_partitions()")
    admin.execute("SET TimeZone = 'UTC'")
    last = partition("candles", utc_today(admin) + timedelta(days=14))
    admin.execute(
        sql.SQL("ALTER TABLE market.candles DETACH PARTITION market.{}").format(
            sql.Identifier(last)
        )
    )
    try:
        with (
            connect("kbot_archive") as archive,
            pytest.raises(errors.RaiseException, match="is not the partition"),
        ):
            archive.execute("SELECT market.prepare_partitions()")
    finally:
        admin.execute(sql.SQL("DROP TABLE market.{}").format(sql.Identifier(last)))
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.prepare_partitions()").fetchone() == (1,)


def test_only_kbot_archive_prepares_and_seals_and_only_kbot_retire_retires(
    connect: Connect, admin: psycopg.Connection
) -> None:
    def allowed(role: str) -> list[bool]:
        return [
            admin.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, function)
            ).fetchone()[0]
            for function in PARTITION_FUNCTIONS
        ]

    assert allowed("kbot_archive") == [True, True, False]
    assert allowed("kbot_retire") == [False, False, True]
    for role in ("kbot_ingest", "kbot_backup", "kbot_upload", "kbot_web", "kbot_fn_owner"):
        assert allowed(role) == [False, False, False], role
    gone = admin.execute("SELECT to_regprocedure('market.retire_day(date)')").fetchone()
    assert gone == (None,), "the retirement of E3 is dropped by 0005"
    public = admin.execute(
        "SELECT count(*) FROM pg_proc p, aclexplode(p.proacl) a"
        " WHERE p.oid = ANY(%s::regprocedure[]) AND a.grantee = 0",
        (list(PARTITION_FUNCTIONS),),
    ).fetchone()
    assert public == (0,)
    with connect("kbot_archive") as archive, pytest.raises(errors.InsufficientPrivilege):
        archive.execute("SELECT market.retire_day('2000-01-01', %s)", (uuid.uuid4(),))
    with connect("kbot_ingest") as ingest, pytest.raises(errors.InsufficientPrivilege):
        ingest.execute("SELECT market.prepare_partitions()")


def test_a_sealed_day_keeps_its_rows_and_takes_no_new_one(
    connect: Connect, partitions: Partitions
) -> None:
    day = date(2020, 1, 15)
    partitions(day, day)
    with connect("kbot_ingest") as ingest:
        slot(ingest, midnight(day) + timedelta(seconds=10))
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (12,)
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (0,)
        sealed = archive.execute("SELECT count(*) FROM market.archive_seals WHERE day = %s", (day,))
        assert sealed.fetchone() == (1,)
    with connect("kbot_ingest") as ingest:
        with pytest.raises(errors.CheckViolation):
            slot(ingest, midnight(day) + timedelta(seconds=20))
        kept = ingest.execute(
            "SELECT count(*) FROM market.depth_slot_status WHERE symbol = %s AND slot_start >= %s"
            " AND slot_start < %s",
            (SYMBOL, midnight(day), midnight(day) + timedelta(days=1)),
        )
        assert kept.fetchone() == (1,)


def test_a_day_is_sealed_only_72_hours_after_its_end_and_once_closed(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    recent = utc_today(admin) - timedelta(days=3)
    with connect("kbot_archive") as archive:
        with pytest.raises(errors.RaiseException, match="72 h"):
            archive.execute("SELECT market.seal_day(%s)", (recent,))
        with pytest.raises(errors.RaiseException):
            archive.execute("SELECT market.seal_day(NULL)")
    open_day = date(2020, 2, 15)
    partitions(open_day, open_day)
    with connect("kbot_ingest") as ingest:
        ingest.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('SPOT', 'OPEN-USDT', 'trade', %s, 'S1', 1, 0, 0, 0)",
            (midnight(open_day) + timedelta(hours=12),),
        )
    with (
        connect("kbot_archive") as archive,
        pytest.raises(errors.RaiseException, match="not closed"),
    ):
        archive.execute("SELECT market.seal_day(%s)", (open_day,))


def test_a_day_recorded_out_of_the_universe_closes_whole_and_is_sealed(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    """F5E3C2-09: an instrument recorded out of the universe (one the feed kept) is of the
    instruments the recorder closes, the same ones market.seal_day checks: closed, its day
    has its 1440 minutes, and it is sealed and archived with its rows."""
    day = date(2020, 4, 21)
    partitions(day, day)
    start, held = midnight(day), "HELD-USDT"
    end = start + timedelta(days=1)
    with connect("kbot_ingest") as ingest:
        ingest.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('SPOT', %s, 'trade', %s, 'S1', 1, 0, 0, 0)",
            (held, start + timedelta(hours=12)),
        )
        found = store.traded_instruments(ingest, start, end)
        next_day = store.traded_instruments(ingest, end, end + timedelta(days=1))
    assert ("SPOT", held) in found, f"F5E3C2-09 | {found}"
    assert ("SPOT", held) not in next_day, f"F5E3C2-09 | {next_day}"
    with (
        connect("kbot_archive") as archive,
        pytest.raises(errors.RaiseException, match="not closed"),
    ):
        archive.execute("SELECT market.seal_day(%s)", (day,))
    with connect("kbot_ingest") as ingest:
        store.close_day(ingest, "SPOT", held, start)
    statuses = admin.execute(
        "SELECT count(*) FROM market.minute_status"
        " WHERE symbol = %s AND minute_start >= %s AND minute_start < %s",
        (held, start, end),
    ).fetchone()
    assert statuses == (1440,), f"F5E3C2-09 | {statuses}"
    generation = archive_day(connect, day)
    exported = admin.execute(
        "SELECT row_count FROM market.archive_files"
        " WHERE generation_id = %s AND table_name = 'minute_status'",
        (generation,),
    ).fetchone()
    assert exported is not None and exported[0] >= 1440, f"F5E3C2-09 | {exported}"


def test_retire_drops_an_archived_old_day_once(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    day = date(2019, 6, 15)
    partitions(day, day)
    with connect("kbot_ingest") as ingest:
        slot(ingest, midnight(day) + timedelta(seconds=10))
    generation = archive_day(connect, day)
    assert retire(connect, day, generation) == (12,)
    assert not any(exists(admin, partition(table, day)) for table in KEYS)
    retired = admin.execute(
        "SELECT generation_id FROM market.archive_retirements WHERE day = %s", (day,)
    )
    assert retired.fetchall() == [(generation,)]
    assert retire(connect, day, generation) == (0,)


def test_retire_refuses_and_changes_nothing(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    """A recent day, a generation of another day, a generation that is not eligible, one
    whose external copy was revoked, and a file with other rows than its partition: refused,
    and every partition stays (E4c-4b, point 6)."""
    with pytest.raises(errors.RaiseException, match="90 days"):
        retire(connect, utc_today(admin) - timedelta(days=10), uuid.uuid4())
    unpublished, other = date(2019, 9, 15), date(2019, 9, 16)
    partitions(unpublished, other)
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (unpublished,))
    with pytest.raises(errors.RaiseException, match="is not a generation of"):
        retire(connect, unpublished, uuid.uuid4())
    of_other = archive_day(connect, other)
    with pytest.raises(errors.RaiseException, match="is not a generation of"):
        retire(connect, unpublished, of_other)
    with connect("kbot_archive") as archive:
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, false, 0)",
            (of_other,),
        )
    with pytest.raises(errors.RaiseException, match="no current external copy"):
        retire(connect, other, of_other)
    mismatch = date(2019, 7, 15)
    partitions(mismatch, mismatch)
    with connect("kbot_ingest") as ingest:
        slot(ingest, midnight(mismatch) + timedelta(seconds=10))
    wrong = archive_day(connect, mismatch, wrong={"depth_slot_status": 0})
    with pytest.raises(errors.RaiseException, match="holds"):
        retire(connect, mismatch, wrong)
    for day in (unpublished, other, mismatch):
        assert all(exists(admin, partition(table, day)) for table in KEYS), day
    assert admin.execute(
        "SELECT count(*) FROM market.archive_retirements WHERE day = ANY(%s)",
        ([unpublished, other, mismatch],),
    ).fetchone() == (0,)


def test_eligible_only_through_make_eligible_with_its_proof(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    """E4c-4b, point 3: the row elegible_para_exclusion_backup needs its proof, so nobody
    writes it but market.make_eligible, which checks verificado_fuera and the external copy
    current (the seal is already a foreign key of the generation); a second call returns 0
    and keeps the first proof."""
    day = date(2019, 10, 15)
    partitions(day, day)
    generation = uuid.uuid4()
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (day,))  # a generation needs its seal
        archive.execute(
            "INSERT INTO market.archive_generations (generation_id, day, schema_version,"
            " format_version, snapshot_at) VALUES (%s, %s, '0003', '1', now())",
            (generation, day),
        )

        def make(result: str = "r.json", sha: str = "b" * 64) -> tuple[int, ...] | None:
            return archive.execute(
                "SELECT market.make_eligible(%s, %s, %s)", (generation, result, sha)
            ).fetchone()

        with pytest.raises(errors.RaiseException, match="eligible only with its proof"):
            archive.execute(
                "INSERT INTO market.archive_generation_states (generation_id, state)"
                " VALUES (%s, 'elegible_para_exclusion_backup')",
                (generation,),
            )
        with pytest.raises(errors.RaiseException, match="unknown generation"):
            archive.execute(
                "SELECT market.make_eligible(%s, 'r.json', %s)", (uuid.uuid4(), "b" * 64)
            )
        with pytest.raises(errors.RaiseException, match="verificado_fuera"):
            make()
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera')",
            (generation,),
        )
        with pytest.raises(errors.RaiseException, match="no current external copy"):
            make()
        for current in (True, False):
            archive.execute(
                "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
                " VALUES (%s, %s, 1)",
                (generation, current),
            )
        with pytest.raises(errors.RaiseException, match="no current external copy"):
            make()  # the last row decides: revoked
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, true, 2)",
            (generation,),
        )
        with pytest.raises(errors.RaiseException, match="SHA-256"):
            make(sha="not a digest")
        assert make() == (1,)
        assert make("other.json", "c" * 64) == (0,)
        with pytest.raises(errors.InsufficientPrivilege):
            archive.execute(
                "INSERT INTO market.archive_proofs (generation_id, day, result, result_sha256)"
                " VALUES (%s, %s, 'x', %s)",
                (generation, day, "d" * 64),
            )
    proofs = admin.execute(
        "SELECT result, result_sha256 FROM market.archive_proofs WHERE generation_id = %s",
        (generation,),
    ).fetchall()
    assert proofs == [("r.json", "b" * 64)]
    with connect("kbot_archive", autocommit=False) as archive:
        archive.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(errors.RaiseException, match="READ COMMITTED"):
            archive.execute("SELECT market.make_eligible(%s, 'r.json', %s)", (generation, "b" * 64))
        archive.rollback()


def test_a_late_book_row_never_names_slots_of_two_days(
    connect: Connect, partitions: Partitions
) -> None:
    """Second review of the E3 design: a row of depth_late_books names slots of one UTC day
    only, so the database refuses a row that crosses midnight."""
    first, second = date(2019, 8, 15), date(2019, 8, 16)
    partitions(first, second)
    before, after = midnight(second) - timedelta(seconds=10), midnight(second)
    with connect("kbot_ingest") as ingest:
        slot(ingest, before)
        slot(ingest, after)
        with pytest.raises(errors.CheckViolation):
            ingest.execute(
                "INSERT INTO market.depth_late_books (market, symbol, depth, slot_start,"
                " first_slot_start, last_slot_start, sequence, published_at, received_at)"
                " VALUES ('SPOT', %s, 5, %s, %s, %s, 1, %s, %s)",
                (SYMBOL, before, before, after, before + timedelta(seconds=1), after),
            )


def test_retiring_a_day_never_changes_what_the_next_one_counts_as(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    """The reviewer's case (second review of the E3 design): a late book of the 15th whose
    range reaches the first slot of the 16th is stored as one row per day, so retiring the
    15th leaves that slot of the 16th counted as fuera_de_plazo."""
    first, second = date(2019, 8, 15), date(2019, 8, 16)
    partitions(first, second)
    before, after = midnight(second) - timedelta(seconds=10), midnight(second)
    book = LateBook(
        "SPOT",
        SYMBOL,
        5,
        before,
        after,
        1,
        before + timedelta(seconds=1),
        after + timedelta(seconds=5),
    )
    with connect("kbot_ingest") as ingest:
        slot(ingest, before)
        slot(ingest, after)
        store.write_late_books(ingest, [book])
        rows = ingest.execute(
            "SELECT slot_start, first_slot_start, last_slot_start FROM market.depth_late_books"
            " WHERE symbol = %s ORDER BY first_slot_start",
            (SYMBOL,),
        ).fetchall()
        assert rows == [(before, before, before), (before, after, after)]
    first_generation = archive_day(connect, first)
    second_generation = archive_day(connect, second)
    assert retire(connect, first, first_generation) == (12,)
    with connect("kbot_ingest") as ingest:
        states = store.slot_states(ingest, "SPOT", SYMBOL, 5, after, after + timedelta(seconds=10))
        assert states == {after: "fuera_de_plazo"}
    assert retire(connect, second, second_generation) == (12,)


def test_late_evidence_of_a_sealed_day_is_left_out(
    connect: Connect, partitions: Partitions
) -> None:
    """02 §3.9: the recorder writes no late evidence of a sealed day. The seal would refuse
    it, and with it the whole tick; it is left out and logged instead."""
    day = date(2018, 7, 10)
    partitions(day, day)
    start = midnight(day)
    last = start + timedelta(minutes=1439)
    with connect("kbot_ingest") as ingest:
        closed_minutes(ingest, "SEALED-USDT", start, 1439)
        ingest.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('SPOT', 'SEALED-USDT', 'trade', %s, 'S1', 0, 0, 0, 0)",
            (last,),
        )
        ingest.execute(
            "INSERT INTO market.minute_status (market, symbol, minute_start, status,"
            " candle_state, flow_channel, flow_state) VALUES ('SPOT', 'SEALED-USDT', %s,"
            " 'sin_operaciones_probable', 'ausencia_sin_trades_probable', 'trade', 'S1')",
            (last,),
        )
        slot(ingest, start + timedelta(seconds=10), symbol="SEALED-USDT")
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (12,)
    with connect("kbot_ingest") as ingest:
        trade = LateTrade("SPOT", "SEALED-USDT", last, last + timedelta(minutes=5))
        assert store.write_late_minutes(ingest, [trade]) == []
        late = LateBook(
            "SPOT",
            "SEALED-USDT",
            5,
            start + timedelta(seconds=10),
            start + timedelta(seconds=10),
            3,
            start + timedelta(seconds=11),
            start + timedelta(seconds=30),
        )
        store.write_late_books(ingest, [late])
        for table in ("trading_seen_late", "depth_late_books"):
            counted = ingest.execute(
                sql.SQL("SELECT count(*) FROM market.{} WHERE symbol = 'SEALED-USDT'").format(
                    sql.Identifier(table)
                )
            )
            assert counted.fetchone() == (0,), table


def test_minutes_are_utc_minutes_and_a_snapshot_stays_in_its_minute(connect: Connect) -> None:
    t0 = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
    with connect("kbot_ingest") as ingest:
        with pytest.raises(errors.CheckViolation):
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES ('SPOT', 'ALIGN-USDT', 'trade', %s, 'S1', 0, 0, 0, 0)",
                (t0 + timedelta(seconds=30),),
            )
        late_slot = t0 + timedelta(seconds=60)
        ingest.execute(
            "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
            " sequence, snapshot_age_ms) VALUES ('SPOT', 'ALIGN-USDT', 5, %s, 'valida', 1, 0)",
            (late_slot,),
        )
        with pytest.raises(errors.CheckViolation):
            ingest.execute(
                "INSERT INTO market.depth_snapshots (market, symbol, depth, minute_start,"
                " slot_start, sequence, published_at, received_at, bids, asks)"
                " VALUES ('SPOT', 'ALIGN-USDT', 5, %s, %s, 1, %s, %s, '[]', '[]')",
                (t0, late_slot, late_slot, late_slot),
            )


def test_a_row_without_its_partition_fails(connect: Connect) -> None:
    """No default partition: a row of a day that was never prepared fails visibly."""
    with connect("kbot_ingest") as ingest, pytest.raises(errors.CheckViolation):
        slot(ingest, datetime(1990, 1, 1, tzinfo=UTC))


# --- migration 0003 on a database of its own ---------------------------------------------


@pytest.fixture
def scratch(connect: Connect, admin: psycopg.Connection) -> Iterator[str]:
    """A new database with migrations 0001 and 0002 applied as kbot_owner."""
    database = "kbot_rebuild_" + uuid.uuid4().hex[:8]
    admin.execute(sql.SQL("CREATE DATABASE {} OWNER kbot_owner").format(sql.Identifier(database)))
    try:
        with connect("postgres", dbname=database, autocommit=False) as conn:
            conn.execute("SET ROLE kbot_owner")
            for migration in ("0001_esquemas_y_limites.sql", "0002_mercado.sql"):
                conn.execute((VERSIONS / migration).read_text(encoding="utf-8"))
            conn.commit()
        yield database
    finally:
        admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))


def rebuild() -> str:
    return (VERSIONS / "0003_particiones.sql").read_text(encoding="utf-8")


def partitioned_tables(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT count(*) FROM pg_partitioned_table").fetchone()
    return row[0] if row else -1


def test_0003_refuses_tables_with_data_and_changes_nothing(connect: Connect, scratch: str) -> None:
    with connect("postgres", dbname=scratch, autocommit=False) as conn:
        conn.execute("SET ROLE kbot_owner")
        slot(conn, datetime(2026, 11, 7, 12, tzinfo=UTC))
        conn.commit()
        with pytest.raises(errors.CheckViolation):
            conn.execute(rebuild())
        conn.rollback()
        assert conn.execute("SELECT count(*) FROM market.depth_slot_status").fetchone() == (1,)
        assert partitioned_tables(conn) == 0


def test_0003_gives_up_if_a_table_is_in_use_and_changes_nothing(
    connect: Connect, scratch: str
) -> None:
    with connect("postgres", dbname=scratch, autocommit=False) as holder:
        holder.execute("SET ROLE kbot_owner")
        holder.execute("LOCK TABLE market.candles IN ACCESS SHARE MODE")
        with connect("postgres", dbname=scratch, autocommit=False) as conn:
            conn.execute("SET ROLE kbot_owner")
            with pytest.raises(errors.LockNotAvailable):
                conn.execute(rebuild())
            conn.rollback()
            assert partitioned_tables(conn) == 0
        holder.rollback()


def test_0003_on_empty_tables_partitions_the_twelve(connect: Connect, scratch: str) -> None:
    """The sequence 0001 -> 0002 -> 0003 on a new database, as the server will apply it."""
    with connect("postgres", dbname=scratch, autocommit=False) as conn:
        conn.execute("SET ROLE kbot_owner")
        conn.execute(rebuild())
        conn.commit()
        assert partitioned_tables(conn) == 12


# --- review of E3a: closed days, sealing under the fences, catalog --------------------------


@pytest.fixture
def test_universe(admin: psycopg.Connection) -> Iterator[None]:
    """The universe rows a test adds, removed when it ends: the universe in force on any
    later day is the latest evaluation before it."""
    yield
    admin.execute("DELETE FROM market.universe_snapshots WHERE criteria_version = 'prueba-e3'")


def in_universe(conn: psycopg.Connection, symbol: str, evaluated_at: datetime) -> None:
    conn.execute(
        "INSERT INTO market.universe_snapshots (evaluated_at, market, symbol, rank, in_universe,"
        " l50_candidate, quote_volume_24h, criteria_version)"
        " VALUES (%s, 'SPOT', %s, 1, true, false, 1, 'prueba-e3')",
        (evaluated_at, symbol),
    )


def closed_minutes(conn: psycopg.Connection, symbol: str, first: datetime, count: int) -> None:
    """``count`` trade minutes from ``first``, S2, each with its terminal status."""
    span = (first, first + timedelta(minutes=count - 1))
    conn.execute(
        "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
        " flow_state, messages, anomalies, sequence_breaks, reconnections)"
        " SELECT 'SPOT', %s, 'trade', g, 'S2', 0, 0, 0, 0"
        " FROM generate_series(%s::timestamptz, %s::timestamptz, interval '1 minute') AS g",
        (symbol, *span),
    )
    conn.execute(
        "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
        " flow_channel, flow_state) SELECT 'SPOT', %s, g, 'sin_explicar',"
        " 'ausencia_no_verificable', 'trade', 'S2'"
        " FROM generate_series(%s::timestamptz, %s::timestamptz, interval '1 minute') AS g",
        (symbol, *span),
    )


def test_a_day_is_closed_only_with_every_minute_of_every_instrument(
    connect: Connect, partitions: Partitions, test_universe: None
) -> None:
    """E3a-02: an instrument of the day's universe with no minute, or with one minute and
    its status, keeps the day open; with its 1,440 statuses, the day is sealed."""
    empty, one, full = date(2018, 3, 10), date(2018, 3, 11), date(2018, 3, 12)
    partitions(empty, full)
    with connect("kbot_ingest") as ingest:
        in_universe(ingest, "UNIV-USDT", midnight(empty))
        closed_minutes(ingest, "UNIV-USDT", midnight(one), 1)
        closed_minutes(ingest, "UNIV-USDT", midnight(full), 1440)
    with connect("kbot_archive") as archive:
        for day in (empty, one):
            with pytest.raises(errors.RaiseException, match="not closed"):
                archive.execute("SELECT market.seal_day(%s)", (day,))
        assert archive.execute("SELECT market.seal_day(%s)", (full,)).fetchone() == (12,)
        sealed = archive.execute(
            "SELECT day FROM market.archive_seals WHERE day BETWEEN %s AND %s", (empty, full)
        )
        assert sealed.fetchall() == [(full,)]


def test_a_write_committed_while_sealing_stops_the_seal(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection
) -> None:
    """E3a-03: a writer holds an uncommitted trade minute; the sealer waits for it at its
    first fence, the writer commits, and the closure check, made after the fences, sees the
    minute without its status: no seal and no fence is left."""
    day = date(2018, 5, 20)
    partitions(day, day)
    outcome: dict[str, object] = {}

    def seal() -> None:
        with connect("kbot_archive") as archive:
            try:
                outcome["result"] = archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone()
            except psycopg.Error as error:
                outcome["error"] = error

    writer = connect("kbot_ingest", autocommit=False)
    try:
        writer.execute(
            "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
            " flow_state, messages, anomalies, sequence_breaks, reconnections)"
            " VALUES ('SPOT', 'RACE-USDT', 'trade', %s, 'S1', 1, 0, 0, 0)",
            (midnight(day) + timedelta(hours=1),),
        )
        sealer = threading.Thread(target=seal)
        sealer.start()
        for _ in range(50):  # until the sealer waits at its first fence
            waiting = admin.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE wait_event_type = 'Lock' AND query LIKE '%seal_day%'"
            ).fetchone()
            if waiting and waiting[0]:
                break
            time.sleep(0.1)
        writer.commit()
        sealer.join(timeout=30)
    finally:
        writer.close()
    assert isinstance(outcome.get("error"), errors.RaiseException), outcome
    assert admin.execute(
        "SELECT count(*) FROM market.archive_seals WHERE day = %s", (day,)
    ).fetchone() == (0,)
    fences = admin.execute(
        "SELECT count(*) FROM pg_constraint WHERE conname LIKE %s", (f"%_p{day:%Y%m%d}_sellada",)
    )
    assert fences.fetchone() == (0,)


def test_seal_runs_only_in_read_committed(connect: Connect, partitions: Partitions) -> None:
    """E3a-03: a snapshot taken before the fences would miss the writes they waited for."""
    day = date(2018, 6, 20)
    partitions(day, day)
    with connect("kbot_archive", autocommit=False) as archive:
        archive.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(errors.RaiseException, match="READ COMMITTED"):
            archive.execute("SELECT market.seal_day(%s)", (day,))
        archive.rollback()


def test_a_partition_with_another_owner_or_grants_stops_prepare(
    connect: Connect, admin: psycopg.Connection, recovery_range: None
) -> None:
    """E3a-04: the catalog check also covers the owner and the privileges of a partition;
    also a privilege on one of its columns, for a role or for PUBLIC (E3a-04, third round); once
    each is undone, prepare goes on finding nothing to create."""
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.prepare_partitions()")
    admin.execute("SET TimeZone = 'UTC'")
    target = sql.Identifier(partition("candles", utc_today(admin) + timedelta(days=14)))
    for change, undo in (
        ("ALTER TABLE market.{} OWNER TO kbot_ingest", "ALTER TABLE market.{} OWNER TO kbot_owner"),
        ("GRANT DELETE ON market.{} TO kbot_ingest", "REVOKE DELETE ON market.{} FROM kbot_ingest"),
        (
            "GRANT UPDATE (close) ON market.{} TO kbot_archive",
            "REVOKE UPDATE (close) ON market.{} FROM kbot_archive",
        ),
        (
            "GRANT SELECT (close) ON market.{} TO PUBLIC",
            "REVOKE SELECT (close) ON market.{} FROM PUBLIC",
        ),
    ):
        admin.execute(sql.SQL(change).format(target))
        try:
            with (
                connect("kbot_archive") as archive,
                pytest.raises(errors.RaiseException, match="is not the partition"),
            ):
                archive.execute("SELECT market.prepare_partitions()")
        finally:
            admin.execute(sql.SQL(undo).format(target))
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.prepare_partitions()").fetchone() == (0,)


def test_a_day_sealed_after_the_check_undoes_only_its_own_evidence(
    connect: Connect, partitions: Partitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3b-01: the day is sealed between the recorder's check and its insert (here the check
    answers «not sealed»). Only the evidence of the sealed day is left out; the rest of the
    transaction, as the rest of a tick, is kept, and nothing is raised."""
    sealed, healthy = date(2018, 8, 10), date(2018, 8, 12)
    partitions(sealed, sealed)
    partitions(healthy, healthy)
    last = midnight(sealed) + timedelta(minutes=1439)
    late = midnight(healthy) + timedelta(hours=1)
    with connect("kbot_ingest") as ingest:
        closed_minutes(ingest, "RACE2-USDT", midnight(sealed), 1439)
        for minute in (last, late):
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES ('SPOT', 'RACE2-USDT', 'trade', %s, 'S1', 0, 0, 0, 0)",
                (minute,),
            )
        ingest.execute(
            "INSERT INTO market.minute_status (market, symbol, minute_start, status,"
            " candle_state, flow_channel, flow_state) VALUES ('SPOT', 'RACE2-USDT', %s,"
            " 'sin_operaciones_probable', 'ausencia_sin_trades_probable', 'trade', 'S1')",
            (last,),
        )
        for day in (sealed, healthy):
            slot(ingest, midnight(day) + timedelta(seconds=10), symbol="RACE2-USDT")
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (sealed,)).fetchone() == (12,)
    monkeypatch.setattr(store, "sealed_days", lambda conn, days: set())

    def book(day: date) -> LateBook:
        at = midnight(day) + timedelta(seconds=10)
        published, received = at + timedelta(seconds=1), at + timedelta(seconds=30)
        return LateBook("SPOT", "RACE2-USDT", 5, at, at, 4, published, received)

    with connect("kbot_ingest") as ingest, ingest.transaction():
        slot(ingest, midnight(healthy) + timedelta(seconds=20), symbol="RACE2-USDT")
        kept = store.write_late_minutes(
            ingest,
            [
                LateTrade("SPOT", "RACE2-USDT", last, last + timedelta(minutes=5)),
                LateTrade("SPOT", "RACE2-USDT", late, late + timedelta(minutes=5)),
            ],
        )
        store.write_late_books(ingest, [book(sealed), book(healthy)])
    assert [item.minute for item in kept if isinstance(item, LateTrade)] == [late]
    with connect("kbot_ingest") as ingest:
        seen = ingest.execute(
            "SELECT minute_start FROM market.trading_seen_late WHERE symbol = 'RACE2-USDT'"
        ).fetchall()
        books = ingest.execute(
            "SELECT first_slot_start FROM market.depth_late_books WHERE symbol = 'RACE2-USDT'"
        ).fetchall()
        healthy_slots = ingest.execute(
            "SELECT count(*) FROM market.depth_slot_status WHERE symbol = 'RACE2-USDT'"
            " AND slot_start >= %s",
            (midnight(healthy),),
        ).fetchone()
    assert seen == [(late,)]
    assert books == [(midnight(healthy) + timedelta(seconds=10),)]
    assert healthy_slots == (2,), "the healthy row of the same transaction is kept"
