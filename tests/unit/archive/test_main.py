"""``python -m kbot.archive``: the exit codes that the daily unit and ``04_verificar.sh`` read
(E4C3-33, DC-03). The database is replaced: what each step reads is tried in tests/db."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from kbot.archive import __main__ as entry
from kbot.archive import archiver

NOW = datetime(2026, 12, 3, 1, 0, tzinfo=UTC)


@contextmanager
def no_database(*_: Any, **__: Any) -> Iterator[object]:
    yield object()


@pytest.fixture(autouse=True)
def without_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(entry.conexion, "connect", no_database)


def catalog(
    monkeypatch: pytest.MonkeyPatch,
    newest: date | None,
    pending: list[tuple[date, datetime]] | None = None,
) -> None:
    monkeypatch.setattr(archiver, "newest_archived_day", lambda _conn: newest)
    monkeypatch.setattr(archiver, "pending_days", lambda _conn: list(pending or []))


@pytest.mark.parametrize(("age", "code"), [(0, 0), (4, 0), (5, 0), (6, 1), (30, 1)])
def test_freshness_holds_while_the_newest_archived_day_is_at_most_5_days_old(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], age: int, code: int
) -> None:
    newest = NOW.date() - timedelta(days=age)
    catalog(monkeypatch, newest)
    assert entry.check(no_database, NOW, 5, 6) == code
    out = capsys.readouterr().out
    label = "FRESHNESS" if code else "freshness"
    assert f"{label}: newest archived day {newest.isoformat()}, {age} days old (at most 5)" in out
    assert "completeness: no sealed day waits for its generation" in out


@pytest.mark.parametrize(("hours", "code"), [(0.5, 0), (5.9, 0), (6.1, 1), (240, 1)])
def test_completeness_fails_when_a_sealed_day_waits_more_than_6_hours(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], hours: float, code: int
) -> None:
    """DC-03: a day in the middle that fails while the later ones are archived. The newest
    archived day is recent, so only the completeness sees it."""
    gap = NOW.date() - timedelta(days=13)
    catalog(monkeypatch, NOW.date() - timedelta(days=4), [(gap, NOW - timedelta(hours=hours))])
    assert entry.check(no_database, NOW, 5, 6) == code
    out = capsys.readouterr().out
    label = "COMPLETENESS" if code else "completeness"
    assert f"{label}: {gap.isoformat()} sealed {hours:.1f} h ago and not archived" in out
    assert "freshness: newest archived day" in out


def test_an_empty_catalog_is_not_taken_as_good(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog(monkeypatch, None)
    assert entry.check(no_database, NOW, 5, 6) == 1
    assert "FRESHNESS: no day archived yet" in capsys.readouterr().out


def test_the_step_takes_other_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog(monkeypatch, datetime.now(UTC).date() - timedelta(days=6))
    assert entry.main(["check"]) == 1
    assert entry.main(["check", "--max-age-days", "6"]) == 0


def test_a_day_that_could_not_be_archived_makes_the_step_fail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The other days are archived, and the unit still ends failed, naming the day."""
    published = [uuid.uuid4(), uuid.uuid4()]

    def pending(*_: Any) -> list[uuid.UUID]:
        failed = {date(2026, 11, 20): "ValueError: not a finite number: NaN"}
        raise archiver.DaysNotArchived(published, failed)

    monkeypatch.setattr(archiver, "archive_pending", pending)
    assert entry.main(["archive", "--root", "/srv/kbot/archive"]) == 1
    out = capsys.readouterr().out
    assert "generations published: 2" in out
    assert "NOT ARCHIVED 2026-11-20 ValueError: not a finite number: NaN" in out


def test_every_day_archived_ends_well(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(archiver, "archive_pending", lambda *_: [uuid.uuid4()])
    assert entry.main(["archive"]) == 0
    assert "generations published: 1" in capsys.readouterr().out


def test_the_recorder_starts_whatever_the_feed_says(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """02 §7.6.6: ``prepare``, without which svc-ingest does not start, only makes partitions; what
    is looked at and pruned has its own step, and that one does fail."""
    calls: list[str] = []

    def fails(*_: object) -> int:
        calls.append("look")
        raise RuntimeError("a look that fails (simulated)")

    monkeypatch.setattr(archiver, "prepare", lambda _conn: 1)
    monkeypatch.setattr(archiver, "prepare_feed", lambda _conn: 4)
    monkeypatch.setattr(archiver, "object_results", fails)
    monkeypatch.setattr(archiver, "prune_feed", lambda *_: calls.append("prune") or ([], None))
    assert entry.main(["prepare"]) == 0 and calls == [], f"R20 | prepare also did {calls}"
    with pytest.raises(RuntimeError, match="simulated"):
        entry.main(["feed"])
    assert calls == ["look"], f"R20 | it prunes after a look that failed: {calls}"
    monkeypatch.setattr(archiver, "object_results", lambda *_: 3)
    assert entry.main(["feed"]) == 0 and calls == ["look", "prune"], f"R20 | {calls}"
    assert "results of released lives objected: 3" in capsys.readouterr().out, "R20 | not said"
