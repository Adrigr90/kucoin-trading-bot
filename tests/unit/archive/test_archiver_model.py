"""The rules of DC-04 for the archiver (02 §3.9, format 3), checked by a Hypothesis machine.

It runs the real ``archive_pending``, ``published_generation`` and ``remove_orphans`` on a
real directory, against a database that keeps what PostgreSQL keeps for them:
- the confirmed generations;
- a session advisory lock that is released only when its backend ends;
- a publication whose client is lost while its backend still has to confirm or abort it.

The faults, one per run and on one pending day:
- a cut before the rename;
- a cut after the rename;
- a COMMIT applied whose answer is lost;
- the session that publishes lost with its COMMIT in flight.

A backend in flight later confirms or aborts. The traces against real PostgreSQL are in
``tests/db/test_archive.py``.

The rules:
- **R1:** a confirmed generation keeps its directory and its bytes, always.
- **R2:** a run that gets the lock and ends with its session alive leaves no directory that
  is not a confirmed generation.
- **R3:** a run that does not get the lock changes nothing.
- **R4:** a day has at most one confirmed generation.
- **R5:** once every backend has settled and no fault is left, one run archives every sealed
  day, with exactly its directories (teardown).
- **R6:** a day is reported as not archived only if it has no confirmed generation.
- **R7** (review DC-06): a run that gets the lock and ends with its session alive moves on. It
  archives every day that was pending when it started, but for the one whose fault left
  nothing published. The days it reports as failed are exactly those, and the generations it
  reports, exactly those it published. A run that stopped after the first failure would pass
  R2, R5 and R6, and only this rule sees it before the final recovery.

A run ends in one of three ways: with what it archived, with ``DaysNotArchived``, or with the
error of a lost session. Any other exception fails the test.
"""

from __future__ import annotations

import errno
import shutil
import tempfile
import uuid
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import hypothesis.strategies as st
import psycopg
from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from kbot.archive import archiver

FAULTS = ("none", "before the rename", "after the rename", "answer lost", "in flight")
FIRST = date(2021, 1, 1)


class Rows(list):  # type: ignore[type-arg]
    def fetchone(self) -> Any:
        return self[0] if self else None

    def fetchall(self) -> list[Any]:
        return list(self)


class Database:
    """What PostgreSQL keeps for the archiver."""

    def __init__(self) -> None:
        self.seals: list[date] = []
        self.confirmed: dict[str, tuple[date, int]] = {}  # generation: (day, order)
        self.in_flight: dict[int, tuple[str, date]] = {}  # backend: its pending generation
        self.lock: int | None = None  # backend that holds the session advisory lock
        self.backends = 0
        self.order = 0

    def confirm(self, generation: str, day: date) -> None:
        self.order += 1
        self.confirmed[generation] = (day, self.order)

    def end(self, backend: int) -> None:
        """A backend ends: its session lock goes with it."""
        if self.lock == backend:
            self.lock = None


class Connection:
    """A client connection to a backend of its own; lost, it raises like psycopg."""

    def __init__(self, db: Database) -> None:
        db.backends += 1
        self.backend = db.backends
        self.db = db
        self.lost = False

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Rows:
        if self.lost:
            raise psycopg.OperationalError("the connection is lost")
        db = self.db
        if query.startswith("SELECT pg_try_advisory_lock"):
            if db.lock in (None, self.backend):
                db.lock = self.backend
                return Rows([(True,)])
            return Rows([(False,)])
        if query.startswith("SELECT pg_advisory_unlock"):
            if db.lock == self.backend:
                db.lock = None
            return Rows([(True,)])
        if query.startswith("SELECT generation_id FROM market.archive_generations WHERE day"):
            (day,) = params
            found = sorted((o, g) for g, (d, o) in db.confirmed.items() if d == day)
            return Rows([(found[-1][1],)] if found else [])
        if query.startswith("SELECT generation_id FROM market.archive_generations"):
            return Rows([(g,) for g in db.confirmed])  # what is not confirmed is not seen
        if query.startswith("SELECT s.day FROM market.archive_seals"):
            archived = {d for d, _ in db.confirmed.values()}
            return Rows([(d,) for d in sorted(db.seals) if d not in archived])
        raise AssertionError(query)

    def close(self) -> None:
        self.lost = True
        if self.backend not in self.db.in_flight:  # otherwise it still has to settle
            self.db.end(self.backend)

    def __enter__(self) -> Connection:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class Archiver(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.root = Path(tempfile.mkdtemp(prefix="kbot_archivador_"))
        self.db = Database()
        self.faults: dict[date, str] = {}
        self.sound = True
        self.real_archive_day = archiver.archive_day
        archiver.archive_day = self.archive_day  # type: ignore[assignment]

    def connect(self) -> Connection:
        return Connection(self.db)

    # -- archive_day, cut where the fault of the day says ----------------------------------
    def archive_day(
        self,
        connect: Callable[[], Connection],
        root: Path,
        day: date,
        *,
        before_publish: Callable[[], None] = lambda: None,
        publisher: Connection | None = None,
    ) -> str:
        generation = str(uuid.uuid4())
        day_dir = root / "market" / day.isoformat()
        day_dir.mkdir(parents=True, exist_ok=True)
        temporary = day_dir / f".g{generation}.tmp"
        temporary.mkdir()
        (temporary / "candles.parquet").write_text(generation, encoding="utf-8")
        fault = self.faults.pop(day, "none")
        if fault == "before the rename":
            raise OSError(errno.EIO, "input/output error")
        temporary.rename(day_dir / f"g{generation}")
        if fault == "after the rename":
            raise RuntimeError("the process stops before the COMMIT")
        before_publish()
        if publisher is None:
            with connect() as own:
                self.publish(own, generation, day, fault)
        else:
            self.publish(publisher, generation, day, fault)
        return generation

    def publish(self, conn: Connection, generation: str, day: date, fault: str) -> None:
        if conn.lost:
            raise psycopg.OperationalError("the connection is lost")
        if fault == "in flight":
            self.db.in_flight[conn.backend] = (generation, day)
            conn.lost = True
            raise psycopg.OperationalError("the connection was lost during the COMMIT")
        self.db.confirm(generation, day)
        if fault == "answer lost":
            raise psycopg.OperationalError("the answer of the COMMIT was lost")

    # -- the archive on the disk -------------------------------------------------------------
    def tree(self) -> dict[str, str]:
        found = {}
        for path in sorted(self.root.rglob("*")):
            if path.is_file():
                found[str(path.relative_to(self.root))] = path.read_text(encoding="utf-8")
        return found

    def directories(self) -> set[str]:
        base = self.root / "market"
        if not base.is_dir():
            return set()
        return {
            f"{day.name}/{entry.name}"
            for day in base.iterdir()
            if day.is_dir()
            for entry in day.iterdir()
        }

    def confirmed_directories(self) -> set[str]:
        return {f"{d.isoformat()}/g{g}" for g, (d, _) in self.db.confirmed.items()}

    # -- rules ---------------------------------------------------------------------------
    @rule()
    def seal(self) -> None:
        self.sound = False
        self.db.seals.append(FIRST + timedelta(days=len(self.db.seals)))
        self.sound = True

    @rule(fault=st.sampled_from(FAULTS), choice=st.integers(min_value=0, max_value=50))
    def run(self, fault: str, choice: int) -> None:
        self.sound = False
        archived = {d for d, _ in self.db.confirmed.values()}
        pending = [d for d in self.db.seals if d not in archived]
        target = pending[choice % len(pending)] if fault != "none" and pending else None
        if target is not None:
            self.faults = {target: fault}
        before = self.tree()
        confirmed_before = set(self.db.confirmed)
        busy = self.db.lock is not None
        lost = False
        failed: set[date] = set()
        try:
            result = archiver.archive_pending(self.connect, self.root)  # type: ignore[arg-type]
        except archiver.DaysNotArchived as failure:
            archived = {d for d, _ in self.db.confirmed.values()}
            assert not set(failure.failed) & archived, (
                "R6: a day is reported not archived only without a confirmed generation"
            )
            failed = set(failure.failed)
            result = list(failure.published)
        except psycopg.OperationalError:
            lost = True  # the session of the lock is gone: nothing more was removed
            result = []
        self.faults = {}
        if busy:
            assert result is None, "R3: the lock was held by another backend"
            assert self.tree() == before, "R3: a run without the lock changes nothing"
        elif not lost:
            assert self.directories() == self.confirmed_directories(), (
                "R2: what is not a confirmed generation is removed"
            )
            # R7 (DC-06): the run moves on. Every day pending when it started is archived in
            # it, but for the one whose fault left nothing published; the days reported as
            # failed are exactly those, and the generations reported, those it published.
            cut = fault in ("before the rename", "after the rename")
            left = {target} if cut and target is not None else set()
            archived = {d for d, _ in self.db.confirmed.values()}
            assert set(pending) - left <= archived, (
                "R7: every healthy pending day is archived in the same run"
            )
            assert failed == left, "R7: the days reported as failed are exactly those that failed"
            published = {str(g) for g in (result or [])}
            assert published == set(self.db.confirmed) - confirmed_before, (
                "R7: the generations reported are exactly those this run published"
            )
        self.sound = True

    @precondition(lambda self: bool(self.db.in_flight))
    @rule(confirm=st.booleans())
    def settle(self, confirm: bool) -> None:
        """The backend in flight finishes its COMMIT, or aborts it, and ends."""
        self.sound = False
        backend = sorted(self.db.in_flight)[0]
        generation, day = self.db.in_flight.pop(backend)
        if confirm:
            self.db.confirm(generation, day)
        self.db.end(backend)
        self.sound = True

    # -- invariants ------------------------------------------------------------------------
    @invariant()
    def r1_a_confirmed_generation_keeps_its_bytes(self) -> None:
        self.sound = False
        for generation, (day, _) in self.db.confirmed.items():
            file = self.root / "market" / day.isoformat() / f"g{generation}" / "candles.parquet"
            assert file.is_file(), f"R1: the files of {generation} are gone"
            assert file.read_text(encoding="utf-8") == generation
        self.sound = True

    @invariant()
    def r4_one_confirmed_generation_per_day(self) -> None:
        self.sound = False
        days = [d for d, _ in self.db.confirmed.values()]
        assert len(days) == len(set(days)), "R4: a day with two confirmed generations"
        self.sound = True

    def teardown(self) -> None:
        try:
            if self.sound:
                for backend in sorted(self.db.in_flight):
                    _, _ = self.db.in_flight.pop(backend)
                    self.db.end(backend)  # aborted
                self.faults = {}
                result = archiver.archive_pending(self.connect, self.root)  # type: ignore[arg-type]
                assert result is not None, "R5: nobody holds the lock any more"
                days = sorted(d for d, _ in self.db.confirmed.values())
                assert days == sorted(self.db.seals), "R5: every sealed day is archived"
                assert self.directories() == self.confirmed_directories(), "R5: nothing else"
        finally:
            archiver.archive_day = self.real_archive_day  # type: ignore[assignment]
            shutil.rmtree(self.root, ignore_errors=True)


TestArchiver = Archiver.TestCase
TestArchiver.settings = settings(max_examples=150, stateful_step_count=25, deadline=None)


def test_trace_dc06_a_failed_day_does_not_hold_back_the_next() -> None:
    """DC-06, as a fixed trace: the first of two pending days fails before its rename, and the
    second is archived in that same run (R7), before any final recovery."""
    machine = Archiver()
    try:
        machine.seal()
        machine.seal()
        machine.run(fault="before the rename", choice=0)
        machine.r1_a_confirmed_generation_keeps_its_bytes()
        machine.r4_one_confirmed_generation_per_day()
    finally:
        machine.teardown()
