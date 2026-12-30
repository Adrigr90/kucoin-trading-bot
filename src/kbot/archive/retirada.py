"""The retirement at 90 days (02 §3.9, point 5; §13.1, point 4, «E4c-4b», point 6).

It runs as ``kbot_retire``, a user apart (E4C4-19): the only one that executes
``market.retire_day``, which ``kbot_archive`` cannot. Its unit gives it, and only it, the
groups ``kbot_archive`` and ``kbot_sync``, to read the restore results and the Parquet; it
writes neither.

For each day the function would admit (older than 90 days, not retired, with a generation
eligible and with its external copy current), from the oldest, it takes the generation by
the total order of point 5 and checks by itself, trusting nothing ``kbot_archive`` wrote in
the base:

- **the proof:** the result ``market.archive_proofs`` keeps exists and is authentic (c), its
  SHA-256 is the one kept, and its ``dias[D]`` is ``cargado``, from ``parquet`` and with that
  generation;
- **the local Parquet is whole:** the twelve files of the generation are under
  ``/srv/kbot/archive`` with the SHA-256 of ``market.archive_files``;
- **the base is what was archived:** in a read-only ``REPEATABLE READ`` transaction, the
  canonical fingerprint of each of the twelve partitions is the one of its file. That
  transaction ends before the call: its snapshot never decides the external copy.

Then it calls ``retire_day(D, G)`` with that very generation, one day per transaction, in a
new ``READ COMMITTED`` one; the function takes the lock, reads the external copy and checks
the age, the seals and the rows again. It stops at the first day that fails, retiring
nothing more. What it checks in the files holds when it checks them: their producer can
change them afterwards (point 3).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import psycopg

from kbot.archive import archiver, elegibilidad
from kbot.core.instancia import INSTANCE

ARCHIVE_ROOT = INSTANCE.data / "archive"
CHUNK = 1 << 20


class Stop(Exception):
    """A check failed: this day is not retired, nor any later one in this run."""


@dataclass
class Report:
    retired: list[tuple[date, str]] = field(default_factory=list)
    stopped: str | None = None


def candidates(conn: psycopg.Connection) -> list[tuple[date, str]]:
    """The days ``retire_day`` would admit, oldest first, each with its generation by the
    total order of point 5: the most recent eligible row by ``recorded_at`` and, on the same
    mark, the greatest ``generation_id`` (E4C4-20)."""
    rows = conn.execute(
        "SELECT DISTINCT ON (g.day) g.day, g.generation_id"
        " FROM market.archive_generations g"
        " JOIN market.archive_generation_states s ON s.generation_id = g.generation_id"
        " AND s.state = 'elegible_para_exclusion_backup'"
        " WHERE g.day < (now() AT TIME ZONE 'UTC')::date - 90"
        " AND NOT EXISTS (SELECT 1 FROM market.archive_retirements r WHERE r.day = g.day)"
        " AND (SELECT e.vigente FROM market.archive_external_status e"
        " WHERE e.generation_id = g.generation_id ORDER BY e.id DESC LIMIT 1) IS TRUE"
        " ORDER BY g.day, s.recorded_at DESC, g.generation_id DESC"
    ).fetchall()
    return [(row[0], str(row[1])) for row in rows]


def check_proof(
    conn: psycopg.Connection,
    day: date,
    generation: str,
    *,
    results: Path,
    recipients: frozenset[str],
    owner: int,
    group: int,
) -> None:
    row = conn.execute(
        "SELECT result, result_sha256 FROM market.archive_proofs WHERE generation_id = %s",
        (generation,),
    ).fetchone()
    if row is None:
        raise Stop(f"{generation} has no proof")
    identifier, sha256 = str(row[0]), str(row[1])
    try:
        result = elegibilidad.authentic(
            results, f"{identifier}.json", recipients, owner=owner, group=group
        )
    except elegibilidad.NotAuthentic as error:
        raise Stop(f"its proof is not authentic now: {error}") from error
    if result.sha256 != sha256:
        raise Stop(f"{identifier}: its bytes are not the ones its proof keeps")
    if elegibilidad.credited(result).get(day) != generation:
        raise Stop(f"{identifier} does not load {day} from the Parquet of {generation}")


def _sha256(path: Path) -> tuple[int, str]:
    """Size and SHA-256 of a regular file, opened without following a link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise Stop(f"{path} is not a regular file")
        digest, size = hashlib.sha256(), 0
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                size += len(chunk)
        return size, digest.hexdigest()
    finally:
        os.close(descriptor)


def check_parquet(conn: psycopg.Connection, generation: str, root: Path) -> None:
    files = conn.execute(
        "SELECT table_name, path, sha256, bytes FROM market.archive_files WHERE generation_id = %s",
        (generation,),
    ).fetchall()
    if sorted(str(f[0]) for f in files) != sorted(archiver.TABLES):
        raise Stop(f"{generation}: not the twelve files of a day")
    for table, path, sha256, size in files:
        try:
            found = _sha256(root / str(path))
        except OSError as error:
            raise Stop(f"{generation}: {table} cannot be read: {error}") from error
        if found != (int(size), str(sha256)):
            raise Stop(f"{generation}: {table} is not the archived file")


def check_base(connect: Callable[[], psycopg.Connection], day: date, generation: str) -> None:
    """The twelve partitions of ``day`` are what was archived, in one read-only snapshot
    that ends here, before the call."""
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        expected = {
            str(table): (int(rows), str(fingerprint))
            for table, rows, fingerprint in conn.execute(
                "SELECT table_name, row_count, fingerprint FROM market.archive_files"
                " WHERE generation_id = %s",
                (generation,),
            ).fetchall()
        }
        for name in archiver.TABLES:
            found = archiver.day_fingerprint(conn, archiver.describe(conn, name), day)
            if (found.rows, found.hexdigest()) != expected.get(name):
                raise Stop(f"{day}: {name} is not what {generation} archived")


def retire(
    connect: Callable[[], psycopg.Connection],
    *,
    results: Path = elegibilidad.RESULTS,
    recipients: frozenset[str],
    owner: int,
    group: int,
    root: Path = ARCHIVE_ROOT,
) -> Report:
    report = Report()
    with connect() as conn:
        days = candidates(conn)
    for day, generation in days:
        try:
            with connect() as conn:
                check_proof(
                    conn,
                    day,
                    generation,
                    results=results,
                    recipients=recipients,
                    owner=owner,
                    group=group,
                )
                check_parquet(conn, generation, root)
            check_base(connect, day, generation)
            with connect() as conn:  # autocommit: one READ COMMITTED transaction
                conn.execute("SELECT market.retire_day(%s, %s)", (day, generation))
        except Stop as error:
            report.stopped = f"{day}: {error}"
            break
        except psycopg.errors.LockNotAvailable as error:  # a copy under way: tomorrow
            report.stopped = f"{day}: its locks, not obtained in 5 s: {error}"
            break
        except psycopg.errors.RaiseException as error:
            report.stopped = f"{day}: {error}"
            break
        report.retired.append((day, generation))
    return report
