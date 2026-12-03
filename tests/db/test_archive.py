"""The archive of a sealed day, in PostgreSQL (02 §3.9, stage E3b; format 3, E4C3-33).

A day with depth rows, flow minutes and a snapshot is sealed and archived as kbot_archive:
one generation of twelve files, also the empty ones, each read back with the rows and the
fingerprint it was written from. A run that stops before publishing leaves nothing
published, and the next one removes what it left; two archivers never work at once. A day
that fails does not stop the next one, and its numerics go to the file as their exact text.
"""

from __future__ import annotations

import errno
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import psycopg
import pyarrow.parquet as pq
import pytest

from kbot.archive import archiver, parquet

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
SYMBOL = "ARCHIVE-USDT"
EXPECTED_ROWS = {"depth_slot_status": 3, "depth_metrics": 1, "depth_snapshots": 1}
EXPECTED_ROWS["data_quality_minute"] = 2


def midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def sealed_day(
    connect: Connect,
    partitions: Partitions,
    day: date,
    bids: str = '[["100", "2"]]',
    notional: tuple[str, str] = ("200", "303"),
) -> None:
    """A closed day (no trade minute, no universe) with rows in four of its tables, sealed.
    ``notional`` is the visible notional of the bids and of the asks of its metrics."""
    partitions(day, day)
    start = midnight(day)
    with connect("kbot_ingest") as ingest:
        for i in range(3):
            ingest.execute(
                "INSERT INTO market.depth_slot_status (market, symbol, depth, slot_start, state,"
                " sequence, snapshot_age_ms) VALUES ('SPOT', %s, 5, %s, 'valida', %s, 0)",
                (SYMBOL, start + timedelta(seconds=10 * i), i + 1),
            )
        ingest.execute(
            "INSERT INTO market.depth_metrics (market, symbol, depth, slot_start, best_bid,"
            " best_ask, mid, spread, bid_levels, ask_levels, bid_quantity, ask_quantity,"
            " bid_notional, ask_notional, bid_notional_10bps, ask_notional_10bps,"
            " bid_notional_50bps, ask_notional_50bps, bid_deepest_price, ask_deepest_price)"
            " VALUES ('SPOT', %s, 5, %s, 100, 101, 100.5, 1, 1, 1, 2, 3, %s, %s,"
            " 0, 0, 0, 0, 100, 101)",
            (SYMBOL, start, *map(Decimal, notional)),
        )
        ingest.execute(
            "INSERT INTO market.depth_snapshots (market, symbol, depth, minute_start, slot_start,"
            " sequence, published_at, received_at, bids, asks)"
            " VALUES ('SPOT', %s, 5, %s, %s, 1, %s, %s, %s, %s)",
            (
                SYMBOL,
                start,
                start,
                start + timedelta(seconds=1),
                start + timedelta(seconds=2),
                bids,
                '[["101", "3"]]',
            ),
        )
        for minute in range(2):
            ingest.execute(
                "INSERT INTO market.data_quality_minute (market, symbol, channel, minute_start,"
                " flow_state, messages, anomalies, sequence_breaks, reconnections)"
                " VALUES ('SPOT', %s, 'obu5', %s, 'S1', 6, 0, 0, 0)",
                (SYMBOL, start + timedelta(minutes=minute)),
            )
    with connect("kbot_archive") as archive:
        assert archive.execute("SELECT market.seal_day(%s)", (day,)).fetchone() == (12,)


def generations(connect: Connect, day: date) -> list[tuple[object, ...]]:
    with connect("kbot_archive") as archive:
        return archive.execute(
            "SELECT g.generation_id, s.state FROM market.archive_generations g"
            " JOIN market.archive_generation_states s ON s.generation_id = g.generation_id"
            " WHERE g.day = %s",
            (day,),
        ).fetchall()


def test_a_sealed_day_is_archived_and_every_file_holds_its_rows(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 4, 10)
    sealed_day(connect, partitions, day)
    published = archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    assert published is not None
    ((generation, state),) = generations(connect, day)
    assert generation in published and state == "archivado_local"
    with connect("kbot_archive") as archive:
        files = archive.execute(
            "SELECT table_name, path, sha256, fingerprint, row_count, bytes"
            " FROM market.archive_files WHERE generation_id = %s",
            (generation,),
        ).fetchall()
        assert sorted(name for name, *_ in files) == sorted(archiver.TABLES)
        for name, path, sha256, fingerprint, rows, size in files:
            file = tmp_path / path
            assert rows == EXPECTED_ROWS.get(name, 0), name
            assert (parquet.sha256(file), file.stat().st_size) == (sha256, size), name
            read = parquet.read_fingerprint(file, archiver.describe(archive, name).columns)
            assert (read.rows, read.hexdigest()) == (rows, fingerprint), name
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path) == []
    assert len(generations(connect, day)) == 1, "an archived day is not archived again"


def test_a_run_that_stops_before_publishing_leaves_nothing_published(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 5, 10)
    sealed_day(connect, partitions, day)

    def stop() -> None:
        raise RuntimeError("the process stops here")

    with pytest.raises(RuntimeError):
        archiver.archive_day(lambda: connect("kbot_archive"), tmp_path, day, before_publish=stop)
    assert generations(connect, day) == []
    left = list((tmp_path / "market" / day.isoformat()).iterdir())
    assert len(left) == 1 and left[0].name.startswith("g"), "the files, never published"
    published = archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    assert published is not None and len(generations(connect, day)) == 1
    assert not left[0].exists(), "the next run removes what was never published"


def test_two_archivers_never_work_at_once(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2017, 6, 10)
    sealed_day(connect, partitions, day)
    with connect("kbot_archive") as other:
        other.execute("SELECT pg_advisory_lock(%s)", (archiver.ARCHIVER_LOCK,))
        assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path) is None
        assert generations(connect, day) == []
        other.execute("SELECT pg_advisory_unlock(%s)", (archiver.ARCHIVER_LOCK,))
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    assert len(generations(connect, day)) == 1


def test_the_daily_check_finds_a_changed_or_unsealed_partition(
    connect: Connect, partitions: Partitions, tmp_path: Path, admin: psycopg.Connection
) -> None:
    """02 §3.9: an archived day keeps its seal and the fingerprint of its generation. Only
    an administrator could break either; the check reports it."""
    day = date(2017, 7, 10)
    sealed_day(connect, partitions, day)
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    assert archiver.verify(lambda: connect("kbot_archive"), [day]) == []
    slots = f"depth_slot_status_p{day:%Y%m%d}"
    admin.execute(f"DELETE FROM market.{slots} WHERE sequence = 3")
    admin.execute(f"ALTER TABLE market.{slots} DROP CONSTRAINT {slots}_sellada")
    problems = archiver.verify(lambda: connect("kbot_archive"), [day])
    assert problems == [
        f"{slots}: it has no seal",
        f"{slots}: 2 rows now, not those of generation {generations(connect, day)[0][0]}",
    ]


def test_a_generation_is_published_only_after_every_sync(
    connect: Connect, partitions: Partitions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E3b-02: the twelve files, then the directory that holds them, then, after the rename,
    the day, market and the root. An I/O error in any of them stops the publication, and
    the next run removes what was left and publishes."""
    day = date(2017, 8, 10)
    sealed_day(connect, partitions, day)
    synced: list[Path] = []
    real_sync = parquet.sync

    def failing(path: Path) -> None:
        synced.append(path)
        if path.name.startswith(".g"):
            raise OSError(errno.EIO, "input/output error")
        real_sync(path)

    def recording(path: Path) -> None:
        synced.append(path)
        real_sync(path)

    monkeypatch.setattr(parquet, "sync", failing)
    with pytest.raises(OSError):
        archiver.archive_day(lambda: connect("kbot_archive"), tmp_path, day)
    assert generations(connect, day) == []
    monkeypatch.setattr(parquet, "sync", recording)
    synced.clear()
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    ((generation, _state),) = generations(connect, day)
    day_dir = tmp_path / "market" / day.isoformat()
    assert [p.name for p in synced[:12]] == [f"{name}.parquet" for name in archiver.TABLES]
    assert synced[12].name.startswith(".g") and synced[12].parent == day_dir
    assert synced[13:] == [day_dir, day_dir.parent, tmp_path]
    assert [p.name for p in day_dir.iterdir()] == [f"g{generation}"], "the failed run is gone"


def test_a_json_null_is_archived_as_json_null_and_never_as_a_missing_value(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    """E3b-03: 'null'::jsonb is a value, not SQL NULL. It is archived as its JCS text."""
    day = date(2017, 9, 10)
    sealed_day(connect, partitions, day, bids="null")
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    ((generation, _state),) = generations(connect, day)
    path = tmp_path / "market" / day.isoformat() / f"g{generation}" / "depth_snapshots.parquet"
    assert pq.read_table(path).column("bids").to_pylist() == ["null"]


WS_TURNOVER = "11659.43858243174537602913322507056"  # WebSocket, 20 Nov 2026: 29 decimals
NOTIONAL_30 = "0.123456789012345678901234567890"  # 30 decimals, with the scale of PostgreSQL


def test_the_real_decimals_are_archived_as_their_exact_text_and_read_back(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    """Format 3 (E4C3-33), from PostgreSQL to the reader: the turnover of 29 decimals that
    stopped the archive, and a notional of 30, go to the file as the text PostgreSQL holds,
    with its scale. The generation is published with the fingerprint of its rows. DuckDB
    reads the text as it is, and the checked conversion gives back every digit, or refuses
    before computing (DC-01). Each file is a table of its own, so each is its own reading."""
    day = date(2018, 1, 10)
    sealed_day(connect, partitions, day, notional=(WS_TURNOVER, NOTIONAL_30))
    generation = archiver.archive_day(lambda: connect("kbot_archive"), tmp_path, day)
    folder = tmp_path / "market" / day.isoformat() / f"g{generation}"
    metrics = folder / "depth_metrics.parquet"
    query = "SELECT bid_notional, ask_notional, typeof(bid_notional), mid FROM read_parquet(?)"
    with duckdb.connect() as reader:
        for path in sorted(folder.glob("*.parquet")):
            parquet.check_duckdb(reader, [path])
        rows = reader.sql(query, params=[str(metrics)]).fetchall()
        exact = parquet.checked_decimal(reader, [metrics], "bid_notional", 38, 30)
        converted = reader.sql(
            f"SELECT {exact} FROM read_parquet(?)",
            params=[str(metrics)],
        ).fetchall()
        with pytest.raises(ValueError, match="1 values do not fit"):
            parquet.checked_decimal(reader, [metrics], "bid_notional", 38, 24)
    assert rows == [(WS_TURNOVER, NOTIONAL_30, "VARCHAR", "100.5")]
    assert converted == [(Decimal(WS_TURNOVER),)]
    assert pq.read_schema(metrics).metadata[b"kbot.format"] == b"3"
    with connect("kbot_archive") as archive:
        version = archive.execute(
            "SELECT format_version FROM market.archive_generations WHERE generation_id = %s",
            (generation,),
        ).fetchone()
    assert version == ("3",)


def test_a_day_that_fails_does_not_stop_the_next_one(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    """E4C3-33: archive stopped at the first day that failed, and nine nights went by. Now a
    day that cannot be archived is reported, leaves nothing in the root, and the following
    day is archived anyway. Every run tries it again; once its cause is gone, it goes too."""
    first, second = date(2018, 2, 10), date(2018, 2, 11)
    for day in (first, second):
        sealed_day(connect, partitions, day)
    blocker = tmp_path / "market" / first.isoformat()
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory", encoding="utf-8")  # the first day has no room

    def archive() -> psycopg.Connection:
        return connect("kbot_archive")

    for _ in range(2):
        with pytest.raises(archiver.DaysNotArchived) as failure:
            archiver.archive_pending(archive, tmp_path)
        assert list(failure.value.failed) == [first]
        assert generations(connect, first) == []
    assert [state for _, state in generations(connect, second)] == ["archivado_local"]
    assert sorted(p.name for p in (tmp_path / "market").iterdir()) == [
        first.isoformat(),
        second.isoformat(),
    ]
    assert [p.name for p in (tmp_path / "market" / second.isoformat()).iterdir()] == [
        f"g{generation}" for generation, _ in generations(connect, second)
    ], "nothing left half done next to the published generation"
    blocker.unlink()
    published = archiver.archive_pending(archive, tmp_path)
    assert published is not None and len(published) == 1
    assert [state for _, state in generations(connect, first)] == ["archivado_local"]
    with archive() as conn:
        assert archiver.newest_archived_day(conn) == second


def published_files(connect: Connect, root: Path, day: date) -> dict[str, str]:
    """The files of the generations of a day, as the catalog names them, with their SHA-256
    on the disk now."""
    with connect("kbot_archive") as archive:
        rows = archive.execute(
            "SELECT f.path FROM market.archive_files f"
            " JOIN market.archive_generations g USING (generation_id) WHERE g.day = %s",
            (day,),
        ).fetchall()
    return {name: parquet.sha256(root / name) for (name,) in rows}


def the_real_archive_day_but(monkeypatch: pytest.MonkeyPatch, day: date, cut: str) -> None:
    """``archive_day`` as it is, also with the lock's session as its publisher, except for
    ``day``, cut at ``cut`` (DC-04)."""
    real_day = archiver.archive_day
    real_sync = parquet.sync

    def cut_short(connect: archiver.Connect, root: Path, this: date, **kwargs: Any) -> object:
        if this != day:
            return real_day(connect, root, this, **kwargs)
        if cut == "before the rename":

            def sync(target: Path) -> None:
                if target.name.startswith(".g"):
                    raise OSError(errno.EIO, "input/output error")
                real_sync(target)

            monkeypatch.setattr(parquet, "sync", sync)
            try:
                return real_day(connect, root, this, **kwargs)
            finally:
                monkeypatch.setattr(parquet, "sync", real_sync)
        if cut == "after the rename":

            def stop() -> None:
                raise RuntimeError("the process stops before the COMMIT")

            return real_day(connect, root, this, before_publish=stop, **kwargs)
        if cut == "after the COMMIT":
            real_day(connect, root, this, **kwargs)
            raise psycopg.OperationalError("the answer of the COMMIT was lost")
        if cut == "session lost":
            publisher = kwargs["publisher"]

            def lose() -> None:
                publisher.close()  # the session of the lock, gone in the middle of it
                raise psycopg.OperationalError("the connection was lost")

            return real_day(connect, root, this, before_publish=lose, **kwargs)
        raise AssertionError(cut)

    monkeypatch.setattr(archiver, "archive_day", cut_short)


CUTS = ["before the rename", "after the rename", "after the COMMIT"]


@pytest.mark.parametrize("cut", CUTS)
def test_a_day_cut_anywhere_never_loses_what_is_published_and_the_next_goes_on(
    connect: Connect,
    partitions: Partitions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cut: str,
) -> None:
    """DC-04: a generation already archived, a day cut at one moment of its publication and
    the day after it. The generation of before keeps every file, byte for byte; the day cut
    is published only if its COMMIT was applied, and then counts as archived even though its
    answer was lost; otherwise nothing of it is left, and the next run archives it. The day
    after is archived in the same run."""
    month = 3 + CUTS.index(cut)  # days of their own for every case
    before, cut_day, after = (date(2021, month, d) for d in (10, 11, 12))
    sealed_day(connect, partitions, before)

    def archive() -> psycopg.Connection:
        return connect("kbot_archive")

    assert archiver.archive_pending(archive, tmp_path)
    kept = published_files(connect, tmp_path, before)
    assert len(kept) == len(archiver.TABLES)
    for day in (cut_day, after):
        sealed_day(connect, partitions, day)
    the_real_archive_day_but(monkeypatch, cut_day, cut)
    if cut == "after the COMMIT":
        published = archiver.archive_pending(archive, tmp_path)
        assert published is not None and len(published) == 2, "the cut day counts as archived"
        assert [state for _, state in generations(connect, cut_day)] == ["archivado_local"]
        assert len(published_files(connect, tmp_path, cut_day)) == len(archiver.TABLES)
    else:
        with pytest.raises(archiver.DaysNotArchived) as failure:
            archiver.archive_pending(archive, tmp_path)
        assert list(failure.value.failed) == [cut_day]
        assert generations(connect, cut_day) == []
        assert list((tmp_path / "market" / cut_day.isoformat()).iterdir()) == []
    assert [state for _, state in generations(connect, after)] == ["archivado_local"]
    assert published_files(connect, tmp_path, before) == kept, "what was published is intact"
    monkeypatch.undo()
    assert archiver.archive_pending(archive, tmp_path) is not None
    assert len(generations(connect, cut_day)) == 1, "the next run archives it, once"
    assert published_files(connect, tmp_path, before) == kept


def test_a_reconciliation_that_cannot_ask_the_database_stops_without_removing(
    connect: Connect, partitions: Partitions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DC-04: when a day fails and the database cannot say whether it was published, the run
    stops there. It tries no more days and removes nothing: the directory of the day cut
    after its rename is still there for the next run to reconcile."""
    first, second = date(2021, 7, 10), date(2021, 7, 11)
    for day in (first, second):
        sealed_day(connect, partitions, day)
    the_real_archive_day_but(monkeypatch, first, "after the rename")

    def unreachable(_conn: psycopg.Connection, _day: date) -> None:
        raise psycopg.OperationalError("the database cannot be reached")

    monkeypatch.setattr(archiver, "published_generation", unreachable)
    with pytest.raises(psycopg.OperationalError, match="cannot be reached"):
        archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    left = list((tmp_path / "market" / first.isoformat()).iterdir())
    assert len(left) == 1 and left[0].name.startswith("g"), "nothing removed"
    assert generations(connect, second) == [], "no more days tried"
    monkeypatch.undo()
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path) is not None
    assert not left[0].exists(), "the next run reconciles it by identity"
    for day in (first, second):
        assert [state for _, state in generations(connect, day)] == ["archivado_local"]


def test_the_session_of_the_lock_lost_while_publishing_stops_without_removing(
    connect: Connect, partitions: Partitions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Residual of DC-04: the generation is published by the session of the lock. If that
    session is lost in the middle of it, nothing can say whether the publication will be
    confirmed, so the run stops without removing anything. Once that session has ended, the
    next run gets the lock, sees the publication settled and archives the day."""
    first, second = date(2021, 10, 10), date(2021, 10, 11)
    for day in (first, second):
        sealed_day(connect, partitions, day)
    the_real_archive_day_but(monkeypatch, first, "session lost")
    with pytest.raises(psycopg.OperationalError):
        archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    left = list((tmp_path / "market" / first.isoformat()).iterdir())
    assert len(left) == 1 and left[0].name.startswith("g"), "nothing removed"
    assert generations(connect, first) == [] and generations(connect, second) == []
    monkeypatch.undo()
    assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path) is not None
    assert not left[0].exists()
    for day in (first, second):
        assert [state for _, state in generations(connect, day)] == ["archivado_local"]


@pytest.mark.parametrize("outcome", ["commit", "rollback"])
def test_a_publication_still_pending_in_the_session_of_the_lock_is_never_removed(
    connect: Connect, partitions: Partitions, tmp_path: Path, outcome: str
) -> None:
    """Residual of DC-04: a previous run whose session still holds the lock, with the
    generation of its day inserted and not confirmed yet. The new run removes nothing while
    that session lives. Once it ends, its publication is settled: confirmed, the generation
    and its files are kept and the day counts as archived; aborted, its files are removed and
    the day is archived again."""
    day = date(2021, 11 if outcome == "commit" else 12, 10)
    sealed_day(connect, partitions, day)
    old = connect("kbot_archive", autocommit=False)
    try:
        old.execute("SELECT pg_advisory_lock(%s)", (archiver.ARCHIVER_LOCK,))
        pending = archiver.archive_day(
            lambda: connect("kbot_archive"), tmp_path, day, publisher=old
        )
        folder = tmp_path / "market" / day.isoformat() / f"g{pending}"
        assert folder.is_dir() and generations(connect, day) == [], "not confirmed yet"
        assert archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path) is None
        assert folder.is_dir(), "nothing removed while the old session lives"
        if outcome == "commit":
            old.commit()
        else:
            old.rollback()
    finally:
        old.close()
    published = archiver.archive_pending(lambda: connect("kbot_archive"), tmp_path)
    ((generation, state),) = generations(connect, day)
    assert state == "archivado_local"
    if outcome == "commit":
        assert generation == pending and folder.is_dir() and published == []
    else:
        assert generation != pending and not folder.exists() and published == [generation]


def test_an_archive_root_that_does_not_exist_is_refused_before_anything(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    """E3b-02, second round: the archiver never creates its root, whose entry would lie in a
    parent it never syncs; the installation of the server creates it (stage E4)."""
    day = date(2017, 10, 10)
    sealed_day(connect, partitions, day)
    missing = tmp_path / "no" / "root"
    with pytest.raises(archiver.ArchiveRootMissing):
        archiver.archive_pending(lambda: connect("kbot_archive"), missing)
    with pytest.raises(archiver.ArchiveRootMissing):
        archiver.archive_day(lambda: connect("kbot_archive"), missing, day)
    assert not (tmp_path / "no").exists()
    assert generations(connect, day) == []


@pytest.mark.parametrize("failing", ["generation", "day", "market", "root"])
def test_an_io_error_in_any_directory_of_the_chain_stops_the_publication(
    connect: Connect,
    partitions: Partitions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
) -> None:
    """E3b-02, second round: an EIO syncing any directory that holds a new entry, from the
    generation to the root, leaves nothing published."""
    day = date(2017, 11, 10) + timedelta(
        days=["generation", "day", "market", "root"].index(failing)
    )
    sealed_day(connect, partitions, day)
    day_dir = tmp_path / "market" / day.isoformat()
    targets = {"day": day_dir, "market": day_dir.parent, "root": tmp_path}
    real_sync = parquet.sync

    def sync(path: Path) -> None:
        if (failing == "generation" and path.name.startswith(".g")) or path == targets.get(failing):
            raise OSError(errno.EIO, "input/output error")
        real_sync(path)

    monkeypatch.setattr(parquet, "sync", sync)
    with pytest.raises(OSError):
        archiver.archive_day(lambda: connect("kbot_archive"), tmp_path, day)
    assert generations(connect, day) == []
