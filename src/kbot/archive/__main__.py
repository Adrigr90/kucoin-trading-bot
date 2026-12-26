"""Run the archive: ``python -m kbot.archive
prepare|seal|verify|archive|feed|check|elegibilidad|retirar`` (02 §3.9).

On the server (E4) a timer runs it as kbot_archive over the Unix socket with peer
authentication; ``KBOT_ARCHIVE_DSN`` and ``--root`` change where it connects and writes.

``feed`` looks in each day of the feed of the simulator for what contradicts the results of the
lives already released, and then prunes the old ones (§7.6.6). It is not in ``prepare``, because
the recorder does not start without it.

``check`` is part of the check of ``04_verificar.sh`` (E4C3-33, DC-03), which looks at the
result of the last run of the unit itself. In UTC, it looks at:
- the freshness: the newest archived day is at most ``--max-age-days`` old;
- the completeness: no sealed day waits for its generation more than ``--max-pending-hours``
  after its seal.

An empty catalog is not taken as good. It exits 1 if anything fails.

``elegibilidad`` is the step of E4c-4b (02 §13.1, point 4, «E4c-4b», point 4): the whole
verifier of the external disk, with its entries, and then ``market.make_eligible`` for each
day that an authentic integral restore loaded from a generation with its external copy
current. A result that is not authentic, or a call the base refuses, is noted and the step
goes on.

``retirar`` is the retirement at 90 days (point 6 of «E4c-4b»), as ``kbot_retire`` over its
own peer connection (``KBOT_RETIRE_DSN``): it checks the proof, the Parquet and the base of
each day by itself before ``market.retire_day``, and stops at the first that fails (exit 1).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from kbot.archive import archiver
from kbot.db.roles import ARCHIVE, DATABASE, RETIRE, SOCKET_DIR

# A day is sealed 72 h after it ends and archived in that same run: the newest archived day
# is normally 4 or 5 days old, and a sealed day waits minutes, not hours (02 §3.9, format 3).
MAX_AGE_DAYS = 5
MAX_PENDING_HOURS = 6


def check(
    connect: archiver.Connect, now: datetime, max_age_days: int, max_pending_hours: int
) -> int:
    """The freshness and the completeness of the archive, each printed on its own lines; 1 if
    either fails. A line in capitals is a problem."""
    with connect() as conn:
        newest = archiver.newest_archived_day(conn)
        pending = archiver.pending_days(conn)
    problems = 0
    if newest is None:
        print("FRESHNESS: no day archived yet")
        problems += 1
    else:
        age = (now.date() - newest).days
        late = age > max_age_days
        label = "FRESHNESS" if late else "freshness"
        print(
            f"{label}: newest archived day {newest.isoformat()}, {age} days old"
            f" (at most {max_age_days})"
        )
        problems += late
    if not pending:
        print("completeness: no sealed day waits for its generation")
    for day, sealed_at in pending:
        waiting = now - sealed_at
        late = waiting > timedelta(hours=max_pending_hours)
        label = "COMPLETENESS" if late else "completeness"
        print(
            f"{label}: {day.isoformat()} sealed {waiting.total_seconds() / 3600:.1f} h ago and"
            f" not archived (at most {max_pending_hours} h)"
        )
        problems += late
    return 1 if problems else 0


def eligibility(connect: archiver.Connect) -> int:
    """The step of E4c-4b, on the server: as kbot_archive, with the lock of the verifier."""
    import grp  # only on the server, which is Linux
    import pwd

    from kbot.archive import elegibilidad, externo

    verifier = externo.Verifier(connect, owner=pwd.getpwnam("kbot_sync").pw_uid)

    def verify() -> externo.Report:
        with externo.exclusive(externo.BASE / "privado"):
            report = verifier.run()
        for generation in report.revoked:
            print("external copy revoked:", generation)
        for generation in report.reproved:
            print("external copy to prove again:", generation)
        for day, generation in report.retired_without_copy:
            # Only the Parquet of the server holds that day now (E4C4-34).
            print(
                "WARNING retired day without a current external copy:",
                day.isoformat(),
                generation,
            )
        return report

    report = elegibilidad.eligibility(
        connect,
        verify,
        recipients=elegibilidad.keys(),
        owner=0,
        group=grp.getgrnam("kbot_archive").gr_gid,
    )
    for problem in report.ignored:
        print("RESULT IGNORED", problem)
    for problem in report.refused:
        print("NOT ELIGIBLE", problem)
    print("generations made eligible:", ", ".join(report.made) or "none")
    return 0


def retirement(dsn: str) -> int:
    """The step of point 6 of «E4c-4b», on the server: as kbot_retire."""
    import grp  # only on the server, which is Linux

    from kbot.archive import elegibilidad, retirada

    def connect() -> psycopg.Connection:
        return psycopg.connect(dsn, autocommit=True)

    report = retirada.retire(
        connect,
        recipients=elegibilidad.keys(),
        owner=0,
        group=grp.getgrnam("kbot_archive").gr_gid,
    )
    for day, generation in report.retired:
        print("retired:", day.isoformat(), generation)
    if report.stopped is not None:
        print("STOPPED", report.stopped)
        return 1
    print("days retired:", len(report.retired))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Historical archive of the market data")
    parser.add_argument(
        "step",
        choices=(
            "prepare",
            "seal",
            "archive",
            "verify",
            "feed",
            "check",
            "elegibilidad",
            "retirar",
        ),
    )
    parser.add_argument("--root", type=Path, default=Path("/var/lib/kbot/archive"))
    parser.add_argument("--max-age-days", type=int, default=MAX_AGE_DAYS)
    parser.add_argument("--max-pending-hours", type=int, default=MAX_PENDING_HOURS)
    arguments = parser.parse_args(argv)
    dsn = os.environ.get("KBOT_ARCHIVE_DSN", f"host={SOCKET_DIR} dbname={DATABASE} user={ARCHIVE}")

    def connect() -> psycopg.Connection:
        return psycopg.connect(dsn, autocommit=True)

    if arguments.step == "prepare":
        with connect() as conn:
            print(f"partitions created: {archiver.prepare(conn)}")
            print(f"partitions of the feed created: {archiver.prepare_feed(conn)}")
    elif arguments.step == "feed":
        # apart from ``prepare``, without which the recorder does not start (02 §7.6.6)
        today = datetime.now(UTC).date()
        with connect() as conn:
            print(f"results of released lives objected: {archiver.object_results(conn, today)}")
            dropped, kept = archiver.prune_feed(conn, today)
        print("days of the feed dropped:", ", ".join(d.isoformat() for d in dropped) or "none")
        if kept is not None:
            print("day of the feed kept by an open hold:", kept.isoformat())
    elif arguments.step == "seal":
        with connect() as conn:
            sealed = archiver.seal(conn, datetime.now(UTC).date())
        print("days sealed:", ", ".join(day.isoformat() for day in sealed) or "none")
    elif arguments.step == "verify":
        problems = archiver.verify(connect)
        for problem in problems:
            print("PROBLEM", problem)
        print(f"archived days checked: {'problems found' if problems else 'all match'}")
        return 1 if problems else 0
    elif arguments.step == "check":
        return check(
            connect, datetime.now(UTC), arguments.max_age_days, arguments.max_pending_hours
        )
    elif arguments.step == "elegibilidad":
        return eligibility(connect)
    elif arguments.step == "retirar":
        return retirement(
            os.environ.get("KBOT_RETIRE_DSN", f"host={SOCKET_DIR} dbname={DATABASE} user={RETIRE}")
        )
    else:
        try:
            generations = archiver.archive_pending(connect, arguments.root)
        except archiver.DaysNotArchived as failure:
            print(f"generations published: {len(failure.published)}")
            for day, error in failure.failed.items():
                print("NOT ARCHIVED", day.isoformat(), error)
            return 1
        if generations is None:
            print("another archiver is running")
            return 1
        print(f"generations published: {len(generations)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
