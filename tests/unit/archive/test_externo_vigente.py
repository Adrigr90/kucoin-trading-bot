"""The current external copy (02 §13.1, point 4, «E4c-4b», point 2): the verifier writes
``market.archive_external_status`` by level, not by change, and each run commits its
revocations, under the lock of the external copy, before it saves the state that drops
them; the reconciliation comes after the save. A fake catalog stands for the database."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.archive import externo
from kbot.upload import durable
from tests.unit.archive.test_externo import DISK, GENERATION, OTHER, Setup


def challenges(s: Setup) -> list[dict[str, Any]]:
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((s.base / "publico").glob("desafio_*.json"))
    ]


def verify(s: Setup, disk: str = DISK) -> externo.Report:
    """A receipt of the disk, then its answer in a later run: the pair is verified."""
    s.send(f"recibo_{disk}.json", s.receipt(disk=disk))
    s.run()
    [challenge] = [c for c in challenges(s) if c["disco"] == disk]
    s.send(f"respuesta_{disk}.json", s.answer(challenge))
    report = s.run()
    assert report.verified == [GENERATION], report
    return report


def corrupt(s: Setup, disk: str = DISK) -> None:
    """The disk sends a receipt whose files are not the server's: its pair is not valid."""
    files = dict(s.files)
    files[next(iter(files))] = b"other bytes"
    s.send(f"recibo_{disk}.json", s.receipt(disk=disk, files=files))


def last(s: Setup) -> tuple[str, bool, int]:
    return s.conn.status[-1]


def test_the_first_run_seeds_a_row_and_a_verification_makes_it_current(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    report = s.run()
    assert s.conn.status == [(GENERATION, False, 0)] and report.recorded == [(GENERATION, False)]
    assert s.run().recorded == []  # by level: the same state writes nothing
    report = verify(s)
    assert report.revoked == [] and report.recorded == [(GENERATION, True)]
    assert last(s) == (GENERATION, True, 1)
    assert s.run().recorded == []
    assert s.conn.status == [(GENERATION, False, 0), (GENERATION, True, 1)]


def test_a_receipt_that_breaks_the_pair_revokes_the_copy(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    verify(s)
    corrupt(s)
    report = s.run()
    assert report.revoked == [GENERATION] and report.recorded == []
    assert last(s) == (GENERATION, False, 0)
    assert s.run().revoked == [] and len(s.conn.status) == 3  # nothing repeated
    # It recovers on its own: the disk sends its right receipt again, and its pair, still
    # verified, holds again (E4c-3).
    s.send(f"recibo_{DISK}.json", s.receipt())
    assert s.run().recorded == [(GENERATION, True)] and last(s) == (GENERATION, True, 1)


def test_with_two_disks_only_the_last_one_retired_revokes(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    verify(s, DISK)
    verify(s, OTHER)
    assert last(s) == (GENERATION, True, 1)  # by level: the second disk writes nothing
    assert s.verifier().retire_disk(DISK) == []
    assert last(s) == (GENERATION, True, 1)
    assert s.verifier().retire_disk(OTHER) == [GENERATION]
    assert last(s) == (GENERATION, False, 0)
    assert s.state()["pares"] == {}


def test_the_revocation_is_committed_before_the_state_that_drops_it(tmp_path: Path) -> None:
    """The save of the state fails: the revocation is already in the base, the entries stay
    pending, and the next run processes them again without writing anything twice."""
    s = Setup(tmp_path)
    verify(s)
    corrupt(s)
    seen: list[tuple[str, bool, int]] = []

    class FailingSave(durable.FileOps):
        def write(self, path: Path, data: bytes) -> None:
            if path.name == ".estado.json.tmp":
                seen.append(last(s))
                raise OSError(errno.EIO, "the save fails")
            super().write(path, data)

    s.ops = FailingSave()
    with pytest.raises(durable.PersistenceError):
        s.run()
    assert seen == [(GENERATION, False, 0)]
    assert s.state()["pares"][f"{GENERATION}|{DISK}"]["valido"] is True  # the old state
    s.ops = durable.REAL
    report = s.run()
    assert report.revoked == [] and report.recorded == [] and len(s.conn.status) == 3
    assert s.state()["pares"][f"{GENERATION}|{DISK}"]["valido"] is False


def test_without_the_lock_nothing_is_saved_and_the_revocation_comes_later(
    tmp_path: Path,
) -> None:
    s = Setup(tmp_path)
    verify(s)
    corrupt(s)
    path = s.base / "privado" / "estado.json"
    before = path.read_bytes()
    s.conn.lock_fails = True
    with pytest.raises(psycopg.errors.LockNotAvailable):
        s.run()
    assert path.read_bytes() == before and last(s) == (GENERATION, True, 1)
    with pytest.raises(psycopg.errors.LockNotAvailable):
        s.verifier().retire_disk(DISK)  # the retirement too: nothing saved
    assert path.read_bytes() == before
    s.conn.lock_fails = False
    assert s.run().revoked == [GENERATION] and last(s) == (GENERATION, False, 0)


@pytest.mark.parametrize(
    "garbage", [b"{not json", b'{"formato": "otro"}', b"[]"], ids=["broken", "format", "list"]
)
def test_a_state_that_cannot_be_read_revokes_everything_and_is_kept_apart(
    tmp_path: Path, garbage: bytes
) -> None:
    s = Setup(tmp_path)
    verify(s)
    (s.base / "privado" / "estado.json").write_bytes(garbage)
    report = s.run()
    assert report.revoked == [GENERATION] and last(s) == (GENERATION, False, 0)
    [kept] = sorted((s.base / "privado").glob("estado.ilegible-*.json"))
    assert kept.read_bytes() == garbage
    # Its receipt, still in recibos/, is read again from the empty state: the pair is
    # valid but not verified, so the PC verifies the generation again.
    pair = s.state()["pares"][f"{GENERATION}|{DISK}"]
    assert pair["valido"] is True and pair["verificado"] is False and pair["desafio"]


def test_a_crash_after_the_save_only_delays_the_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the save and the reconciliation, a verified generation lacks its true until
    the next run: only an omission is lost, the safe side."""
    s = Setup(tmp_path)
    s.run()
    s.send(f"recibo_{DISK}.json", s.receipt())
    s.run()
    [challenge] = challenges(s)
    s.send(f"respuesta_{DISK}.json", s.answer(challenge))
    original = externo.record_external

    def crash(conn: Any, disks: Any, generations: Any = (), *, revocations_only: bool) -> Any:
        if not revocations_only:
            raise RuntimeError("crash before the reconciliation")
        return original(conn, disks, generations, revocations_only=revocations_only)

    monkeypatch.setattr(externo, "record_external", crash)
    with pytest.raises(RuntimeError):
        s.run()
    assert s.state()["pares"][f"{GENERATION}|{DISK}"]["verificado"] is True
    assert last(s) == (GENERATION, False, 0)
    monkeypatch.setattr(externo, "record_external", original)
    assert s.run().recorded == [(GENERATION, True)]
