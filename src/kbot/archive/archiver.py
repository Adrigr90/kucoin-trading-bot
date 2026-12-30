"""Prepare, seal and archive the days of the twelve partitioned tables (02 §3.9, stage E3b).

It runs as kbot_archive. Each step can be repeated safely:

* **prepare:** ``market.prepare_partitions()`` keeps the partitions of [today - 30, today + 14];
  and those of the feed of the simulator, whose days older than 14 are dropped unless an open
  hold keeps them (02 §7.3.7, F5-E3b);
* **seal:** ``market.seal_day(day)`` for each day of [today - 30, today - 3] not sealed yet. A
  day that is not closed, or not 72 h old, is left for a later run;
* **verify:** the daily check: archived days keep their seals and the fingerprint of
  their generation;
* **archive:** every sealed day without a published generation gets one. Its twelve files,
  also the empty ones, are read from one REPEATABLE READ snapshot. They are written in a
  temporary directory, synced, read back and compared with the rows (count and canonical
  fingerprint). The directory is then renamed to its generation, and only then is the
  generation published, in one transaction, with its files and the state archivado_local.
  A run that stops before that leaves a directory that no generation names, and the next
  run removes it. A day that fails is logged with its error, what it left is removed at
  once, and the following days are still archived; the run then reports every day that
  failed (E4C3-33). In the daily unit, ``verify`` runs before ``archive``, so what is
  archived is checked every night even if a new day fails.

The files are of format 3 (``parquet.FORMAT_VERSION``): every ``numeric`` as its exact text.
Generations of formats 1 and 2 are never rewritten.

Two archivers never work at once: a run holds a session advisory lock (``ARCHIVER_LOCK``) and
gives up if another holds it. In E3 nothing leaves the server, nothing is left out of the
backups and nothing is retired (02 §3.9, until stage E4).
"""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import structlog
from psycopg import errors, sql

from kbot.archive import parquet
from kbot.archive.canonical import Fingerprint, json_text

# The twelve partitioned tables and the column of their partition key (migration 0003).
TABLES: dict[str, str] = {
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
SCHEMA_VERSION = "0003"
ARCHIVER_LOCK = 9302
BATCH = 20_000

Connect = Callable[[], psycopg.Connection]

log = structlog.get_logger()


class ArchiveMismatch(Exception):
    """A file read back does not hold the rows it was written from."""


class ArchiveRootMissing(Exception):
    """The root of the archive does not exist. It is created beforehand, durably, by the
    installation of the server (stage E4), never by the archiver: a directory it created
    itself would be an entry of a parent it never syncs (review of E3b, E3b-02)."""


def require_root(root: Path) -> None:
    if not root.is_dir():
        raise ArchiveRootMissing(f"the archive root does not exist: {root}")


@dataclass(frozen=True)
class Table:
    name: str
    key: str
    columns: tuple[parquet.Column, ...]
    primary_key: tuple[str, ...]


@dataclass(frozen=True)
class ArchivedFile:
    table: str
    path: str  # relative to the root of the archive
    sha256: str
    fingerprint: str
    rows: int
    bytes: int


def prepare(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT market.prepare_partitions()").fetchone()
    return int(row[0]) if row else 0


# The four volume tables of the feed of the simulator (02 §7.3.7, F5-E3b), and what was done with
# it in each turn of an account (§7.8.6): partitioned by UTC
# day, never archived nor copied, and pruned after 14 days unless an open hold keeps them.
FEED_VOLUME = ("feed_trades", "feed_marks", "feed_books", "feed_proofs", "feed_turns")
FEED_DAYS = 14


def prepare_feed(conn: psycopg.Connection) -> int:
    """``market.feed_prepare_partitions()``: the partitions of [today - 1, today + 14]."""
    row = conn.execute("SELECT market.feed_prepare_partitions()").fetchone()
    return int(row[0]) if row else 0


def feed_days(conn: psycopg.Connection) -> list[date]:
    """The days of the volume of the feed that have some partition, in order."""
    names = conn.execute(
        "SELECT c.relname FROM pg_catalog.pg_inherits i"
        " JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid"
        " JOIN pg_catalog.pg_class p ON p.oid = i.inhparent"
        " JOIN pg_catalog.pg_namespace n ON n.oid = p.relnamespace"
        " WHERE n.nspname = 'market' AND p.relname = ANY(%s)",
        (list(FEED_VOLUME),),
    ).fetchall()
    days: set[date] = set()
    for (name,) in names:
        try:
            days.add(datetime.strptime(name.rsplit("_p", 1)[1], "%Y%m%d").date())
        except (IndexError, ValueError):
            continue  # not a daily partition: feed_prune_day never touches it
    return sorted(days)


def object_results(conn: psycopg.Connection, today: date) -> int:
    """Looks in each day of the feed for what contradicts the lives already released (02 §7.6.6),
    each in its own transaction (``conn`` in autocommit). Returns how many objections are new."""
    found = 0
    for day in feed_days(conn):
        if day <= today:
            row = conn.execute("SELECT market.object_results(%s)", (day,)).fetchone()
            found += int(row[0]) if row else 0
    return found


def prune_feed(conn: psycopg.Connection, today: date) -> tuple[list[date], date | None]:
    """Drops each day of the volume of the feed older than 14 days, oldest first, each in its
    own transaction (``conn`` in autocommit), that also looks at it for the last time. The first
    day an open hold keeps stops it: the later ones are newer than its desde too. Returns the days
    dropped and the one kept."""
    dropped: list[date] = []
    for day in feed_days(conn):
        if day >= today - timedelta(days=FEED_DAYS):
            break
        try:
            conn.execute("SELECT market.feed_prune_day(%s)", (day,))
        except errors.RaiseException as error:
            if "open hold" in str(error):
                return dropped, day
            raise
        dropped.append(day)
    return dropped, None


def seal(conn: psycopg.Connection, today: date) -> list[date]:
    """Seals each day of [today - 30, today - 3] not sealed yet, oldest first, each in its
    own transaction (``conn`` in autocommit). Returns the days sealed now."""
    already = {
        row[0]
        for row in conn.execute(
            "SELECT day FROM market.archive_seals WHERE day >= %s", (today - timedelta(days=30),)
        ).fetchall()
    }
    sealed: list[date] = []
    for offset in range(30, 2, -1):
        day = today - timedelta(days=offset)
        if day in already:
            continue
        try:
            row = conn.execute("SELECT market.seal_day(%s)", (day,)).fetchone()
        except errors.RaiseException as error:
            log.info("day_not_sealed", day=day.isoformat(), reason=error.diag.message_primary)
            continue
        if row and row[0]:
            sealed.append(day)
    return sealed


def describe(conn: psycopg.Connection, name: str) -> Table:
    """Columns, in table order, and primary key of a partitioned table, from the catalog."""
    relation = f"market.{name}"
    columns = conn.execute(
        "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)"
        " FROM pg_catalog.pg_attribute a WHERE a.attrelid = %s::regclass"
        " AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
        (relation,),
    ).fetchall()
    key = conn.execute(
        "SELECT a.attname FROM pg_catalog.pg_index i"
        " JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)"
        " WHERE i.indrelid = %s::regclass AND i.indisprimary"
        " ORDER BY array_position(i.indkey::int2[], a.attnum)",
        (relation,),
    ).fetchall()
    return Table(
        name,
        TABLES[name],
        # Format 3 (E4C3-33): every numeric goes to the file as its exact text.
        tuple(parquet.Column(column, sql_type, numeric_text=True) for column, sql_type in columns),
        tuple(row[0] for row in key),
    )


def _batches(conn: psycopg.Connection, table: Table, day: date) -> Iterator[list[Sequence[Any]]]:
    """The rows of the day, in primary key order, with jsonb as its JCS text. A jsonb is read
    as text, so the JSON null stays the text null and only an SQL NULL is None (review of
    E3b, E3b-03)."""
    json_columns = {i for i, c in enumerate(table.columns) if c.sql_type == "jsonb"}
    selected = [
        sql.SQL("{}::text").format(sql.Identifier(c.name))
        if i in json_columns
        else sql.Identifier(c.name)
        for i, c in enumerate(table.columns)
    ]
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    query = sql.SQL(
        "SELECT {columns} FROM market.{table} WHERE {key} >= %s AND {key} < %s ORDER BY {order}"
    ).format(
        columns=sql.SQL(", ").join(selected),
        table=sql.Identifier(table.name),
        key=sql.Identifier(table.key),
        order=sql.SQL(", ").join(sql.Identifier(c) for c in table.primary_key),
    )
    with conn.cursor(name=f"archive_{table.name}") as cursor:
        cursor.execute(query, (start, start + timedelta(days=1)))
        while batch := cursor.fetchmany(BATCH):
            if json_columns:
                batch = [
                    tuple(
                        json_text(json.loads(v)) if i in json_columns and v is not None else v
                        for i, v in enumerate(row)
                    )
                    for row in batch
                ]
            yield batch


def day_fingerprint(conn: psycopg.Connection, table: Table, day: date) -> Fingerprint:
    """The rows and the canonical fingerprint of one day of a table, exactly as its archive
    file holds them. The copies of sealed days (stage E4c) record it per partition, so a
    copy and a generation of the same day can be compared without reading either file."""
    fingerprint = Fingerprint([c.name for c in table.columns])
    for batch in _batches(conn, table, day):
        for row in batch:
            fingerprint.add(row)
    return fingerprint


def archive_day(
    connect: Connect,
    root: Path,
    day: date,
    *,
    before_publish: Callable[[], None] = lambda: None,
    publisher: psycopg.Connection | None = None,
) -> uuid.UUID:
    """Writes, verifies and publishes one generation of a sealed day.

    ``publisher`` is the connection whose transaction publishes it: ``archive_pending``
    passes the session that holds the archiver's lock (residual of DC-04), so that while that
    session lives nobody else publishes or removes, and the next run removes nothing before
    it gets the lock, that is, before this publication is settled. Without it (a direct call),
    the publication goes in a connection of its own."""
    generation = uuid.uuid4()
    day_dir = root / "market" / day.isoformat()
    temporary = day_dir / f".g{generation}.tmp"
    require_root(root)
    # One level at a time inside the root: each new entry lies in a directory synced below.
    for directory in (day_dir.parent, day_dir):
        directory.mkdir(exist_ok=True)
    temporary.mkdir()
    files: list[ArchivedFile] = []
    with connect() as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with conn.transaction():
            moment = conn.execute("SELECT now()").fetchone()
            snapshot_at = moment[0] if moment else None
            for name in TABLES:
                table = describe(conn, name)
                path = temporary / f"{name}.parquet"
                metadata = {
                    "kbot.generation": str(generation),
                    "kbot.day": day.isoformat(),
                    "kbot.table": name,
                    "kbot.format": parquet.FORMAT_VERSION,
                    "kbot.schema": SCHEMA_VERSION,
                }
                written = parquet.write(path, table.columns, _batches(conn, table, day), metadata)
                read = parquet.read_fingerprint(path, table.columns)
                if (read.rows, read.hexdigest()) != (written.rows, written.hexdigest()):
                    raise ArchiveMismatch(f"{day} {name}: the file does not hold its rows")
                files.append(
                    ArchivedFile(
                        name,
                        f"market/{day.isoformat()}/g{generation}/{name}.parquet",
                        parquet.sha256(path),
                        written.hexdigest(),
                        written.rows,
                        path.stat().st_size,
                    )
                )
    # The files were synced as they were written. Now the directory that holds them, and,
    # after the rename, every directory up to the root, so that the generation is on disk
    # before it is published; any error stops it (review of E3b, E3b-02).
    parquet.sync(temporary)
    final = day_dir / f"g{generation}"
    temporary.rename(final)
    for directory in (day_dir, day_dir.parent, root):
        parquet.sync(directory)
    before_publish()
    if publisher is None:
        with connect() as conn:
            _publish(conn, generation, day, snapshot_at, files)
    else:
        _publish(publisher, generation, day, snapshot_at, files)
    log.info("day_archived", day=day.isoformat(), generation=str(generation))
    return generation


def _publish(
    conn: psycopg.Connection,
    generation: uuid.UUID,
    day: date,
    snapshot_at: object,
    files: Sequence[ArchivedFile],
) -> None:
    """The generation, its files and its state archivado_local, in one transaction."""
    with conn.transaction():
        conn.execute(
            "INSERT INTO market.archive_generations (generation_id, day, schema_version,"
            " format_version, snapshot_at) VALUES (%s, %s, %s, %s, %s)",
            (generation, day, SCHEMA_VERSION, parquet.FORMAT_VERSION, snapshot_at),
        )
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO market.archive_files (generation_id, day, table_name, path, sha256,"
                " fingerprint, row_count, bytes) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (generation, day, f.table, f.path, f.sha256, f.fingerprint, f.rows, f.bytes)
                    for f in files
                ],
            )
        conn.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'archivado_local')",
            (generation,),
        )


def verify(connect: Connect, days: Sequence[date] | None = None) -> list[str]:
    """The daily check (02 §3.9). Every archived day still in the database must keep the seal
    on its twelve partitions, and their rows must still have the count and the canonical
    fingerprint of its latest generation. Read in one REPEATABLE READ snapshot. Returns the
    problems found, also logged as errors; an empty list means everything matches. ``days``
    limits the check to those days."""
    problems: list[str] = []
    with connect() as conn:
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with conn.transaction():
            latest = conn.execute(
                "SELECT DISTINCT ON (g.day) g.day, g.generation_id"
                " FROM market.archive_generations g"
                " WHERE NOT EXISTS (SELECT 1 FROM market.archive_retirements r WHERE r.day = g.day)"
                " ORDER BY g.day, g.recorded_at DESC"
            ).fetchall()
            for day, generation in latest:
                if days is not None and day not in days:
                    continue
                stored = {
                    row[0]: (row[1], row[2])
                    for row in conn.execute(
                        "SELECT table_name, row_count, fingerprint FROM market.archive_files"
                        " WHERE generation_id = %s",
                        (generation,),
                    ).fetchall()
                }
                for name in TABLES:
                    partition = f"{name}_p{day:%Y%m%d}"
                    sealed = conn.execute(
                        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_constraint c"
                        " WHERE c.conrelid = to_regclass(%s) AND c.conname = %s"
                        " AND c.contype = 'c' AND NOT c.convalidated)",
                        (f"market.{partition}", f"{partition}_sellada"),
                    ).fetchone()
                    if not sealed or not sealed[0]:
                        problems.append(f"{partition}: it has no seal")
                    table = describe(conn, name)
                    running = Fingerprint([c.name for c in table.columns])
                    for batch in _batches(conn, table, day):
                        for row in batch:
                            running.add(row)
                    if (running.rows, running.hexdigest()) != stored.get(name):
                        problems.append(
                            f"{partition}: {running.rows} rows now, not those of generation"
                            f" {generation}"
                        )
    for problem in problems:
        log.error("archive_check_failed", problem=problem)
    return problems


def remove_orphans(conn: psycopg.Connection, root: Path) -> list[Path]:
    """Removes the directories of generations that were never published: what a run that
    stopped before publishing left behind. Called only while holding ``ARCHIVER_LOCK``."""
    published = {
        str(row[0]) for row in conn.execute("SELECT generation_id FROM market.archive_generations")
    }
    removed: list[Path] = []
    base = root / "market"
    if not base.is_dir():
        return removed
    for day_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        for entry in sorted(day_dir.iterdir()):
            name = entry.name
            if name.startswith(".g") and name.endswith(".tmp"):
                generation = name[2:-4]
            elif name.startswith("g"):
                generation = name[1:]
            else:
                continue
            if generation not in published:
                shutil.rmtree(entry)
                removed.append(entry)
                log.warning("unpublished_generation_removed", path=str(entry))
    return removed


class DaysNotArchived(Exception):
    """Some sealed days could not be archived; every other pending day was (E4C3-33)."""

    def __init__(self, published: list[uuid.UUID], failed: dict[date, str]) -> None:
        self.published = published
        self.failed = failed
        detail = "; ".join(f"{day.isoformat()}: {error}" for day, error in failed.items())
        super().__init__(f"days not archived: {detail}")


def archive_pending(connect: Connect, root: Path) -> list[uuid.UUID] | None:
    """Archives every sealed day without a generation. None if another archiver runs.

    A day that fails does not stop the others (E4C3-33), and nothing published is ever
    removed (DC-04). Every generation is published by the session that holds the lock, so
    while it lives nobody else publishes or removes. An exception does not prove that nothing
    was published: a COMMIT may be applied and its answer lost. So that same session looks the
    day up first, and its answer is final because its own transaction is over: if the day has
    a generation now, it counts as archived. Otherwise what was not published is removed by
    identity (``remove_orphans``). If the session is lost, or the lookup or the removal fails,
    the run stops there, removing nothing more: a COMMIT in flight could still be confirmed.
    The next run removes nothing before it gets the lock, which PostgreSQL releases only when
    the old session's process ends, with its transaction settled. Once every pending day has
    been tried, ``DaysNotArchived`` names the days that failed and the generations that were
    published. There is no cursor: every run tries again every pending day."""
    require_root(root)
    with connect() as lock:
        row = lock.execute("SELECT pg_try_advisory_lock(%s)", (ARCHIVER_LOCK,)).fetchone()
        if not row or not row[0]:
            log.info("archiver_busy")
            return None
        try:
            remove_orphans(lock, root)
            days = [
                row[0]
                for row in lock.execute(
                    "SELECT s.day FROM market.archive_seals s WHERE NOT EXISTS ("
                    "   SELECT 1 FROM market.archive_generations g WHERE g.day = s.day)"
                    " AND NOT EXISTS ("
                    "   SELECT 1 FROM market.archive_retirements r WHERE r.day = s.day)"
                    " ORDER BY s.day"
                ).fetchall()
            ]
            published: list[uuid.UUID] = []
            failed: dict[date, str] = {}
            for day in days:
                try:
                    # Published by the session of the lock (residual of DC-04).
                    published.append(archive_day(connect, root, day, publisher=lock))
                except Exception as error:
                    # Any failure of the day (DC-04): reconciled with the database before
                    # anything else, and only then does the run go on with the next day.
                    reason = f"{type(error).__name__}: {error}"
                    # Either of these may raise: then the run stops here, removing nothing more.
                    found = published_generation(lock, day)
                    if found is not None:
                        log.warning(
                            "day_published_despite_an_error",
                            day=day.isoformat(),
                            generation=str(found),
                            error=reason,
                        )
                        published.append(found)
                        continue
                    failed[day] = reason
                    log.error("day_not_archived", day=day.isoformat(), error=reason)
                    remove_orphans(lock, root)
            if failed:
                raise DaysNotArchived(published, failed)
            return published
        finally:
            lock.execute("SELECT pg_advisory_unlock(%s)", (ARCHIVER_LOCK,))


def published_generation(conn: psycopg.Connection, day: date) -> uuid.UUID | None:
    """The latest published generation of a day, if it has one."""
    row = conn.execute(
        "SELECT generation_id FROM market.archive_generations WHERE day = %s"
        " ORDER BY recorded_at DESC LIMIT 1",
        (day,),
    ).fetchone()
    return row[0] if row else None


def newest_archived_day(conn: psycopg.Connection) -> date | None:
    """The newest day with a published generation (freshness, DC-03)."""
    row = conn.execute("SELECT max(day) FROM market.archive_generations").fetchone()
    return row[0] if row else None


def pending_days(conn: psycopg.Connection) -> list[tuple[date, datetime]]:
    """Every sealed day without a generation nor a retirement, with the moment of its seal
    (completeness, DC-03): a day is archived in the same run that seals it."""
    return [
        (row[0], row[1])
        for row in conn.execute(
            "SELECT s.day, s.recorded_at FROM market.archive_seals s WHERE NOT EXISTS ("
            "   SELECT 1 FROM market.archive_generations g WHERE g.day = s.day)"
            " AND NOT EXISTS ("
            "   SELECT 1 FROM market.archive_retirements r WHERE r.day = s.day)"
            " ORDER BY s.day"
        ).fetchall()
    ]
