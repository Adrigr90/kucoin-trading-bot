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
from tests.unit.archive.test_externo import DAY, DISK, GENERATION, OTHER, Setup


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


class FailingWrite(durable.FileOps):
    """The write of one file fails, as with a full disk."""

    def __init__(self, name: str, error: int = errno.EIO) -> None:
        self.name, self.error = name, error

    def write(self, path: Path, data: bytes) -> None:
        if path.name == self.name:
            raise OSError(self.error, "the write fails")
        super().write(path, data)


def trues(s: Setup) -> int:
    return sum(1 for generation, current, _ in s.conn.status if current)


def answer_again(s: Setup) -> externo.Report:
    """The PC answers the challenge that is pending for the disk; a later run checks it."""
    [challenge] = [c for c in challenges(s) if c["disco"] == DISK]
    s.send(f"respuesta_{DISK}.json", s.answer(challenge))
    return s.run()


def test_a_revocation_is_not_undone_by_the_entries_left_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E4C4-30: the false is committed and the save fails; then more entries than one run
    reads sort before the receipt that revoked. The run that does not reach it writes no
    true, and the pair, older than the revocation, must be proved again."""
    s = Setup(tmp_path)
    verify(s)
    corrupt(s)
    s.ops = FailingWrite(".estado.json.tmp")
    with pytest.raises(durable.PersistenceError):
        s.run()
    s.ops = durable.REAL
    assert last(s) == (GENERATION, False, 0) and trues(s) == 1
    monkeypatch.setattr(externo, "PER_RUN", 2)
    for n in range(3):
        s.send(f"basura_{n}.json", {"tipo": "basura"})  # sorted before recibo_*
    report = s.run()
    assert report.complete is False and report.recorded == [] and trues(s) == 1
    assert report.reproved == [GENERATION]
    pair = s.state()["pares"][f"{GENERATION}|{DISK}"]
    assert pair["verificado"] is False and pair["desafio"]
    assert s.run().recorded == [] and trues(s) == 1  # the receipt that revoked, at last
    assert s.state()["pares"][f"{GENERATION}|{DISK}"]["valido"] is False
    # It recovers with new evidence: the right receipt, and the answer to its challenge.
    s.send(f"recibo_{DISK}.json", s.receipt())
    assert s.run().recorded == []
    assert answer_again(s).recorded == [(GENERATION, True)] and trues(s) == 2


def test_a_retirement_whose_save_fails_is_not_undone_by_the_old_state(tmp_path: Path) -> None:
    """E4C4-30, without a queue: retire_disk commits the false and its save fails. The next
    run loads the state of before the retirement and writes no true from it; the pair is
    proved again, and only a new answer makes the copy current."""
    s = Setup(tmp_path)
    verify(s)
    s.ops = FailingWrite(".estado.json.tmp")
    with pytest.raises(durable.PersistenceError):
        s.verifier().retire_disk(DISK)
    s.ops = durable.REAL
    assert last(s) == (GENERATION, False, 0)
    report = s.run()
    assert report.recorded == [] and report.reproved == [GENERATION]
    assert last(s) == (GENERATION, False, 0) and trues(s) == 1
    [entry] = json.loads((s.base / "publico" / "generaciones.json").read_text(encoding="utf-8"))
    assert entry["verificada_en_discos"] == []  # the PC proves it again
    assert s.run().recorded == [] and trues(s) == 1
    assert answer_again(s).recorded == [(GENERATION, True)]


def broken_pairs(state: dict[str, Any]) -> None:
    del state["pares"]


def pairs_as_a_list(state: dict[str, Any]) -> None:
    state["pares"] = []


def valid_as_text(state: dict[str, Any]) -> None:
    for pair in state["pares"].values():
        pair["valido"] = "false"


@pytest.mark.parametrize("damage", [broken_pairs, pairs_as_a_list, valid_as_text])
def test_a_state_with_its_marker_but_not_its_structure_counts_as_unreadable(
    tmp_path: Path, damage: Any
) -> None:
    """E4C4-32: a state that keeps its marker but not the structure or the types the
    verifier reads from it is kept apart, counts as empty, and revokes everything."""
    s = Setup(tmp_path)
    verify(s)
    state = s.state()
    damage(state)
    garbage = json.dumps(state).encode()
    (s.base / "privado" / "estado.json").write_bytes(garbage)
    report = s.run()
    assert report.revoked == [GENERATION] and last(s) == (GENERATION, False, 0)
    [kept] = sorted((s.base / "privado").glob("estado.ilegible-*.json"))
    assert kept.read_bytes() == garbage
    assert s.run().recorded == []  # and the evidence it held makes nothing current


def test_a_lost_state_revokes_before_any_public_write(tmp_path: Path) -> None:
    """E4C4-32: with the private state gone, the revocation goes into the base before
    anything is published, so a full disk under the public files cannot stop it."""
    s = Setup(tmp_path)
    verify(s)
    (s.base / "privado" / "estado.json").unlink()
    s.ops = FailingWrite(".discos.json.tmp", errno.ENOSPC)
    with pytest.raises(durable.PersistenceError):
        s.run()
    assert last(s) == (GENERATION, False, 0)


def test_a_retired_day_without_a_current_copy_is_said_while_it_lasts(tmp_path: Path) -> None:
    """E4C4-34: a day retired with G, whose external copy is no longer current, goes in
    every run, for the journal and in avisos.json for the PC, until a disk proves G again."""
    s = Setup(tmp_path)
    s.conn.retirements = [(DAY, GENERATION)]
    verify(s)
    avisos = s.base / "publico" / "avisos.json"
    assert json.loads(avisos.read_text(encoding="utf-8")) == {"retirados_sin_copia_vigente": []}
    corrupt(s)
    report = s.run()
    assert report.revoked == [GENERATION]
    assert report.retired_without_copy == [(DAY, GENERATION)]
    warning = {"retirados_sin_copia_vigente": [{"dia": DAY.isoformat(), "generacion": GENERATION}]}
    assert json.loads(avisos.read_text(encoding="utf-8")) == warning
    assert s.run().retired_without_copy == [(DAY, GENERATION)]  # while it lasts
    s.send(f"recibo_{DISK}.json", s.receipt())
    report = s.run()
    assert report.recorded == [(GENERATION, True)] and report.retired_without_copy == []
    assert json.loads(avisos.read_text(encoding="utf-8")) == {"retirados_sin_copia_vigente": []}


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

    def crash(
        conn: Any, disks: Any, generations: Any = (), *, revocations_only: bool, **more: Any
    ) -> Any:
        if not revocations_only:
            raise RuntimeError("crash before the reconciliation")
        return original(conn, disks, generations, revocations_only=revocations_only, **more)

    monkeypatch.setattr(externo, "record_external", crash)
    with pytest.raises(RuntimeError):
        s.run()
    assert s.state()["pares"][f"{GENERATION}|{DISK}"]["verificado"] is True
    assert last(s) == (GENERATION, False, 0)
    monkeypatch.setattr(externo, "record_external", original)
    assert s.run().recorded == [(GENERATION, True)]
