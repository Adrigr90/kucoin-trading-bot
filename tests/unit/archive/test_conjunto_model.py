"""The joint fault model of «E4c-4b» (02 §13.1, point 4, «E4c-4b», point 9; E4C4-36).

**The domain.** One sealed day D, with its twelve partitions in the base and its day copy on
the server and in the bucket. The archive makes generations of D (G1, G2, G3) with their
Parquet on the server; two external disks copy them, send receipts (right or wrong) and
answer the challenges of the verifier; the owner retires a disk and brings it back. Integral
restores leave results, authentic or not (partial, by another key, from the day copy, with
another mode); a result file can be lost or rewritten by its producer, and a Parquet file of
the server can be damaged. The eligibility runs, with or without its verifier first, and a
compromised ``kbot_archive`` can call ``make_eligible`` with whatever it likes (point 3).
Hot copies (with or without a usable listing, so with or without class 1) and copies before
an update are made; a copy can die after its number, lose the end of its run, or have its
publication lost after the base ended it ``publicada``. The server deletes its day copy and
the bucket its own, whose ``DELETE`` can be lost until the next cycle; the retirement runs.
On the verifier: its save fails, its state is lost or has its marker but not its structure
(E4C4-32), entries that sort before the receipts fill its reads (E4C4-30), and its lock is
not obtained.

**What is real and what is not.** The verifier (``kbot.archive.externo.Verifier``, with its
durable state, its public files and the files of the PCs), the eligibility
(``kbot.archive.elegibilidad``), the hot copy and the copy before an update
(``kbot.backup.local.hot_copy`` and ``previa_copy``, whose decisions of what to leave out run
as they are; only ``pg_dump``, ``age``, the snapshot and the fingerprints of the tables are
replaced), the retention of the day copies of the server (``local.day_copies_retention``),
the backups of a day copy (``kbot.upload.retention.backups``) and the retirement
(``kbot.archive.retirada.retire``, except its read of the partitions, ``check_base``, which
reads the partitions of the fake base). The base is a fake (``Base``): it keeps the tables
and does what the SQL functions check (``make_eligible``, ``retire_day``, the backup runs and
the four functions of the deletions); those functions are tested against PostgreSQL in
tests/db (test_elegibilidad_sql.py, test_retirada_sql.py, test_copias_dia.py). The deletion
in the bucket follows the decision of kbot-upload (the backups of the copies and the
authorization), whose own protocol has its model in tests/unit/upload/test_borrados_model.py.
The restore is not run: a step writes the result it would leave.

**The oracle**, after every step, from the model's own record of what it did (the results it
wrote as authentic, the evidence each disk gave, what exists), never from what the components
decided:

- **I1:** every copy published and kept restores complete with what still exists: each day
  it leaves out by class 1 has its day copy on the server or in the bucket, or the Parquet of
  the generation it fixes whole on the server or entire on a disk; each day it leaves out by
  class 2, that Parquet. It leaves out each day once, and lists the days retired before it
  only as retired (E4C4-21): their partitions no longer exist.
- **I2:** a day is retired only with the result its proof names in place, authentic by the
  model's record, with the bytes the proof keeps and crediting that day from the Parquet of
  that generation; that Parquet whole on the server; and the external copy current.
- **I3:** no eligible row without its proof; and each proof the eligibility makes names a
  result the model wrote as authentic, with its bytes, crediting the day and the generation.
- **I4:** no copy before an update depends on a day copy.
- **I5:** a copy leaves out by class 2 only generations whose external copy is current when it
  is made; an intention of deletion, of either destination, is given only with its backups
  current, no copy en curso and no copy published that the service did not see; and no copy
  published after an intention of the bucket fixes its objects by class 1. The backups are
  those the copies kept need, from the model's own record of the copies it published (each
  generation one of them fixes D with, by class 1 or class 2), not only those the intention
  names; one that fixes D by class 1 without a generation allows no intention (E4C4-36).
  Each new intention of each queue is checked, from a cursor of its own.
- **V** (the evidence of the verifier, E4C4-30 and E4C4-32): a ``true`` for G is written only
  while a disk in use has given, for G, a right receipt and an answer, and one of them after
  the last ``false`` of G; a lost or broken state, and a retirement, forget the evidence.
  Only what a run read counts, which the model works out on its own (E4C4-36): the entries
  in recibos/, seen in the directory itself by their identity as files (``identity_of``),
  not by their bytes, also those it did not write, and never a name no longer there;
  each run reads, in the order of their names, those not read since they were put there, up
  to the quota; a run that does not end, none; a lost state makes them all unread again.

At the end the faults stop and the disks prove what they hold: each generation held whole by
a disk in use becomes current again (the recovery).

The random sequences rarely reach some orders, so fixed traces of the same machine go with
them: the two counterexamples of E4C4-30, the one of E4C4-32, a proof lost, rewritten or
with its Parquet damaged before the retirement, a compromised ``make_eligible`` (with a
result that does not exist, and with one in place that does not credit the generation), the
two generations, the lost ends of the copies, a copy while a ``DELETE`` of the bucket is
pending, a copy by class 1 before the day has a generation, a copy by class 1 with a
generation that never becomes current, a retired day whose day copy is still in the bucket,
and the whole sequence. Three tests of the oracle itself inject what a wrong component would
write and expect its rule. The mutants of the code against this model, and what kills each,
are in 02 (E4C4-36).
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import itertools
import json
import os
import shutil
import stat
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import psycopg
import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from kbot.archive import archiver, elegibilidad, externo, retirada
from kbot.backup import local
from kbot.upload import durable, retention
from tests.unit.archive.test_externo import DISK, OTHER, FakeConn, Setup, _Rows
from tests.unit.archive.test_externo_model import Fast
from tests.unit.upload.support import FakeDeletions, publish

D = date(2026, 7, 1)
GENERATIONS = [str(uuid.UUID(int=k, version=4)) for k in (1, 2, 3)]
DISKS = (DISK, OTHER)
ROWS = 7
FINGERPRINT = "f" * 64
MAIN = "age1" + "q" * 58
RECOVERY = "age1" + "p" * 58
FOREIGN = "age1" + "z" * 58
KEYS = frozenset({MAIN, RECOVERY})
DAY_COPY = f"{local.DAY_PREFIX}{D.isoformat()}"
BUCKET_OBJECTS = local.bucket_objects(DAY_COPY)
LINUX = sys.platform == "linux"
VERIFIER_FAULTS = ("none", "save", "lost", "broken", "junk", "lock")
RESULT_KINDS = ("authentic", "partial", "foreign", "day_copy", "mode")
COPY_FAULTS = ("none", "dies", "end_lost", "publication_lost")
PHASES = ("cold", "proved", "accredited", "copied")


class Oracle(AssertionError):
    """A rule of the oracle is broken: told apart from an error of the harness."""


def check(condition: bool, rule_name: str, detail: str) -> None:
    if not condition:
        raise Oracle(f"{rule_name}: {detail}")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def identity_of(path: Path) -> tuple[Any, ...]:
    """What the file system says an entry of recibos/ is, read by the model itself: its
    device, its inode with the inode's generation where the file system gives one (ext4
    gives a new one each time it allocates an inode, so a file made after another is deleted
    never takes its identity), its size and its time. A file put in place anew is another
    one, also with the bytes and the time of the one before; one changed in place changes
    its size or its time."""
    info = os.lstat(path)
    generation = None
    if LINUX and stat.S_ISREG(info.st_mode):
        import fcntl  # only on Linux

        with contextlib.suppress(OSError):
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                generation = fcntl.ioctl(descriptor, 0x80087601, bytes(8))  # FS_IOC_GETVERSION
            finally:
                os.close(descriptor)
    return (info.st_dev, info.st_ino, generation, info.st_size, info.st_mtime_ns)


@dataclass
class LiveDeletions(FakeDeletions):
    """The four functions of the deletions of one destination, reading the base when they
    are called, as ``authorize_day_copy_deletion`` does."""

    base: Any = None

    def authorize(
        self, day: date, objects: Any, identities: Any, generations: Any, last_run: int
    ) -> int | None:
        self.eligible = self.base.eligible_days()
        self.current = {g: self.base.generations[g][0] for g in self.base.current_generations()}
        self.in_progress = self.base.in_progress()
        self.last_published = self.base.last_published()
        return super().authorize(day, objects, identities, generations, last_run)


class Base(FakeConn):
    """The tables of the archive, of the copies and of the deletions, and what the SQL
    functions check, as the components query them."""

    def __init__(self) -> None:
        super().__init__({})
        self.generations = {}
        self.states = {}
        self.archived: dict[str, int] = {}  # recorded_at of each generation
        self.eligible_at: dict[str, int] = {}  # recorded_at of its eligible row
        self.proofs: dict[str, tuple[str, str]] = {}
        self.sealed = {D}
        self.partitions: dict[date, dict[str, tuple[int, str]]] = {
            D: dict.fromkeys(archiver.TABLES, (ROWS, FINGERPRINT))
        }
        self.clock = itertools.count(1)
        self.runs: dict[int, str] = {}  # market.backup_runs
        self.server = LiveDeletions(base=self)
        self.bucket = LiveDeletions(base=self)

    # -- what the base knows -------------------------------------------------------------
    def last_status(self, generation: str) -> bool | None:
        for found, current, _ in reversed(self.status):
            if found == generation:
                return current
        return None

    def current_generations(self) -> list[str]:
        return sorted(g for g in self.generations if self.last_status(g) is True)

    def eligible_days(self) -> set[date]:
        return {self.generations[g][0] for g in self.eligible_at if self.last_status(g) is True}

    def retired(self) -> dict[date, str]:
        return dict(self.retirements)

    def in_progress(self) -> bool:
        return "en_curso" in self.runs.values()

    def last_published(self) -> int:
        return max((n for n, s in self.runs.items() if s == "publicada"), default=0)

    def begin(self, _name: str) -> int:
        for number, state in self.runs.items():
            if state == "en_curso":
                self.runs[number] = "fallida"
        number = len(self.runs) + 1
        self.runs[number] = "en_curso"
        return number

    def end(self, number: int, state: str, objects: list[str]) -> str:
        if self.runs.get(number) != "en_curso":
            return self.runs.get(number, "fallida")
        if state == "publicada" and set(objects) & self.bucket._named():
            state = "fallida"
        self.runs[number] = state
        return state

    def archive(self, generation: str, files: dict[str, bytes]) -> None:
        self.generations[generation] = (D, files)
        self.states[generation] = {"archivado_local"}
        self.archived[generation] = next(self.clock)

    def _files(self, generation: str) -> list[tuple[str, str, str, int]]:
        return [
            (Path(path).stem, path, sha(data), len(data))
            for path, data in sorted(self.generations[generation][1].items())
        ]

    # -- the queries -----------------------------------------------------------------------
    def execute(self, query: Any, params: tuple[Any, ...] = ()) -> Any:
        text = " ".join((query if isinstance(query, str) else query.as_string(None)).split())
        if text.startswith("SELECT market.make_eligible("):
            return _Rows([(self._make_eligible(*params),)])
        if text.startswith("SELECT market.retire_day("):
            return _Rows([(self._retire_day(*params),)])
        if "JOIN market.archive_seals k" in text or "now() AT TIME ZONE 'UTC'" in text:
            # local.class_two and retirada.candidates: D is older than 90 days here.
            retired = self.retired()
            chosen = {}
            for generation in self.eligible_at:
                day = self.generations[generation][0]
                if day in retired or day not in self.sealed:
                    continue
                if self.last_status(generation) is not True:
                    continue
                key = (self.eligible_at[generation], generation)
                if day not in chosen or key > chosen[day]:
                    chosen[day] = key
            return _Rows(sorted((day, key[1]) for day, key in chosen.items()))
        if text.startswith("SELECT day FROM market.archive_seals"):
            return _Rows([(day,) for day in sorted(self.sealed)])
        if text.startswith("SELECT DISTINCT g.day FROM market.archive_generations g"):
            return _Rows([(day,) for day in sorted(self.eligible_days())])
        if text.startswith("SELECT g.generation_id FROM market.archive_generations g WHERE"):
            return _Rows([(g,) for g in self.current_generations()])
        if text.startswith("SELECT DISTINCT ON (day) day, generation_id"):
            newest: dict[date, tuple[int, str]] = {}
            for generation, (day, _) in self.generations.items():
                if day in params[0]:
                    key = (self.archived[generation], generation)
                    newest[day] = max(newest.get(day, key), key)
            return _Rows(sorted((day, key[1]) for day, key in newest.items()))
        if text.startswith("SELECT table_name, row_count, fingerprint FROM market.archive_files"):
            return _Rows([(t, ROWS, FINGERPRINT) for t, _, _, _ in self._files(params[0])])
        if text.startswith("SELECT table_name, path, sha256, bytes FROM market.archive_files"):
            return _Rows(self._files(params[0]) if params[0] in self.generations else [])
        if text.startswith("SELECT result, result_sha256 FROM market.archive_proofs"):
            proof = self.proofs.get(params[0])
            return _Rows([proof] if proof else [])
        if text.startswith("SELECT market.object_has_deletion_intent('cubo'"):
            return _Rows([(params[0] in self.bucket._named(),)])
        return super().execute(query, params)

    def _make_eligible(self, generation: str, result: str, digest: str) -> int:
        def refuse(why: str) -> psycopg.errors.RaiseException:
            return psycopg.errors.RaiseException(f"make_eligible: {generation} {why}")

        if generation not in self.generations:
            raise refuse("unknown")
        if self.generations[generation][0] not in self.sealed:
            raise refuse("not sealed")
        if "verificado_fuera" not in self.states[generation]:
            raise refuse("not verificado_fuera")
        if self.last_status(generation) is not True:
            raise refuse("has no current external copy")
        if generation in self.eligible_at:
            return 0
        if not result or not digest:
            raise refuse("needs its result and its SHA-256")
        self.proofs[generation] = (result, digest)
        self.eligible_at[generation] = next(self.clock)
        self.states[generation].add("elegible_para_exclusion_backup")
        return 1

    def _retire_day(self, day: date, generation: str) -> int:
        def refuse(why: str) -> psycopg.errors.RaiseException:
            return psycopg.errors.RaiseException(f"retire_day: {day} {generation} {why}")

        if day in self.retired():
            return 0
        if self.generations.get(generation, (None,))[0] != day:
            raise refuse("not a generation of the day")
        if generation not in self.eligible_at:
            raise refuse("not eligible")
        if generation not in self.proofs:
            raise refuse("has no proof")
        if self.last_status(generation) is not True:
            raise refuse("has no current external copy")
        if day not in self.sealed:
            raise refuse("not sealed")
        if {t: r for t, (r, _) in self.partitions.get(day, {}).items()} != dict.fromkeys(
            archiver.TABLES, ROWS
        ):
            raise refuse("rows")
        del self.partitions[day]
        self.retirements.append((day, generation))
        return 12


class FailingSave(Fast):
    def write(self, path: Path, data: bytes) -> None:
        if path.name == ".estado.json.tmp":
            raise OSError(errno.EIO, "the save of the state fails")
        super().write(path, data)


class Joint(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.folder = Path(tempfile.mkdtemp(prefix="kbot-conjunto-"))
        self.s = Setup(self.folder)
        shutil.rmtree(self.s.root)
        self.s.root.mkdir()
        self.base = Base()
        self.s.conn = self.base
        self.s.ops = Fast()
        self.results = self.folder / "resultados"
        self.results.mkdir()
        self.copies = self.folder / "copias"
        self.copies.mkdir()
        probe = self.results / "sonda"
        probe.write_bytes(b"")
        info = probe.stat()
        probe.unlink()
        self.owner, self.group = info.st_uid, info.st_gid
        self.mode = elegibilidad.RESULT_MODE if LINUX else stat.S_IMODE(info.st_mode)
        self.copy_fault = "none"
        self.verifier_fault = "none"
        self.patches = contextlib.ExitStack()
        self._patch()
        day_copy = publish(self.copies, DAY_COPY, b"day", dia=D.isoformat())
        self.day_identities = [
            day_copy.manifest["volcado"]["sha256_cifrado"],
            local.sha256_file(day_copy.path / local.MANIFEST),
        ]
        # The model's own record.
        self.t = 0
        self.tick = 0  # one per run of the verifier or retirement of a disk
        self.made: list[str] = []  # generations archived, in order
        self.holds: dict[str, set[str]] = {d: set() for d in DISKS}
        self.in_use = set(DISKS)
        self.damaged: set[str] = set()
        self.in_bucket = True
        self.listing = True
        self.receipt: dict[str, tuple[str, bool]] = {}  # placed and not yet processed
        self.placed: dict[str, tuple[str, bool]] = {}  # the receipt in place, per disk
        self.unread: set[str] = set()  # entries in recibos/ not read since last written
        self.seen: dict[str, tuple[Any, ...]] = {}  # each entry in recibos/, by identity_of
        self.answer: dict[str, str] = {}
        self.valid: dict[tuple[str, str], int] = {}  # a right receipt processed, when
        self.answered: dict[tuple[str, str], int] = {}  # an answer processed, when
        self.false_at: dict[str, int] = {}
        self.ledger: dict[str, tuple[str, date, str]] = {}  # authentic results
        self.number = itertools.count(1)
        self.kept: list[local.Copy] = []  # the copies published, all kept
        self.intentions_seen = 0
        self.bucket_intention_at: int | None = None
        self.bucket_pending: Any = None  # an intention whose DELETE was lost
        self.copy_fault = "none"
        self.verifier_fault = "none"

    # -- the harness -----------------------------------------------------------------------
    def _patch(self) -> None:
        base = self.base
        joint = self

        def run(command: list[str]) -> str:
            target = next((c for c in command if c.startswith("--file=")), None)
            if target is not None:
                Path(target[len("--file=") :]).write_bytes(b"dump " + os.urandom(8))
            return "16"

        def encrypt(plain: Path, temporary: Path, _recipients: Path) -> dict[str, Any]:
            data = plain.read_bytes()
            plain.unlink()
            (temporary / local.DUMP).write_bytes(b"age " + data)
            return {
                "archivo": local.DUMP,
                "sha256_claro": sha(data),
                "sha256_cifrado": sha(b"age " + data),
            }

        def begin(_dsn: str, name: str) -> int:
            return base.begin(name)

        def end(_dsn: str, number: int, state: str, objects: list[str]) -> str:
            if joint.copy_fault == "end_lost":
                raise psycopg.OperationalError("the end of the run is lost")
            return base.end(number, state, list(objects))

        original_finish = local._finish

        def finish(*args: Any) -> local.Copy:
            if joint.copy_fault == "publication_lost":
                raise OSError(errno.EIO, "the publication is lost")
            return original_finish(*args)

        def check_base(_connect: Any, day: date, generation: str) -> None:
            expected = {t: (ROWS, FINGERPRINT) for t, _, _, _ in base._files(generation)}
            if base.partitions.get(day) != expected:
                raise retirada.Stop(f"{day}: not what {generation} archived")

        replaced: dict[tuple[Any, str], Any] = {
            (externo, "PER_RUN"): 3,
            (retirada, "check_base"): check_base,
            (local, "_connect"): lambda _dsn: base,
            (local, "begin_run"): begin,
            (local, "end_run"): end,
            (local, "_finish"): finish,
            (local, "_snapshot"): lambda _conn: ("instantanea", joint.s.now),
            (local, "table_fingerprints"): lambda *_a, **_k: {},
            (local, "catalog_fingerprint"): lambda _conn: "catalogo",
            (local, "versions"): lambda _conn: {"alembic": ["0005"]},
            (local, "_tool"): lambda name: name,
            (local, "_run"): run,
            (local, "_encrypt_and_drop"): encrypt,
            (local, "recipients"): lambda _path: sorted(KEYS),
            (local, "_sealed_fingerprints"): lambda _directory: {},
        }
        if not LINUX:  # a new file's own mode stands for 0640 where there are no modes
            replaced[(elegibilidad, "RESULT_MODE")] = self.mode
        for (module, name), value in replaced.items():
            self.patches.enter_context(mock.patch.object(module, name, value))

    def teardown(self) -> None:
        try:
            self._recover()
        finally:
            self.patches.close()
            self.remove()

    def remove(self) -> None:
        for path in self.folder.rglob("*"):  # a result left read-only, where there are no modes
            with contextlib.suppress(OSError):
                path.chmod(stat.S_IREAD | stat.S_IWRITE)
        shutil.rmtree(self.folder, ignore_errors=True)

    def _step(self) -> None:
        self.t += 1
        self.s.now += timedelta(minutes=30)

    @contextlib.contextmanager
    def watched(self) -> Iterator[None]:
        """Every intention a step gives, of each destination, checked against I5 when it is
        given: the backups the model's own copies need, not only those the request names."""
        server, bucket = len(self.base.server.intentions), len(self.base.bucket.intentions)
        try:
            yield
        finally:
            new = self.base.server.intentions[server:] + self.base.bucket.intentions[bucket:]
            for intention in new:
                needed = self._backups_needed()
                check(
                    needed is not None,
                    "I5",
                    f"{intention}: a copy kept fixes {DAY_COPY} by class 1 without a generation",
                )
                for generation in sorted((needed or set()) | set(intention["generations"])):
                    current = self.base.last_status(generation) is True
                    check(current, "I5", f"{intention}: {generation} not current")
                check(not self.base.in_progress(), "I5", f"{intention}: a copy en curso")
                unseen = self.base.last_published() > intention["last_run"]
                check(not unseen, "I5", f"{intention}: a copy published unseen")

    def _backups_needed(self) -> set[str] | None:
        """The generations the copies kept need to restore D without its day copy (E4C4-25),
        from the model's own record of the copies it published: the one each copy fixes for
        D, by class 1 or by class 2. None if one fixes the day copy by class 1 without a
        generation: then nothing may take the day copy."""
        needed: set[str] = set()
        for made in self.kept:
            for entry in made.manifest["dias_excluidos"]:
                if entry["dia"] != D.isoformat():
                    continue
                if entry["generacion"] is None:
                    return None
                needed.add(entry["generacion"])
        return needed

    def _rows(self, since: int) -> None:
        """The rows of the external status written since ``since``, in their order: each
        false moves the barrier of its generation, each true needs evidence after it (V)."""
        for generation, current, _ in self.base.status[since:]:
            if current:
                evident = self._evidence(generation)
                check(evident, "V", f"true for {generation} without evidence after its false")
            else:
                self.false_at[generation] = self.tick

    def _evidence(self, generation: str) -> bool:
        since = self.false_at.get(generation, -1)
        return any(
            (disk, generation) in self.valid
            and (disk, generation) in self.answered
            and max(self.valid[disk, generation], self.answered[disk, generation]) >= since
            for disk in DISKS
        )

    def _forget(self, disks: tuple[str, ...] = DISKS) -> None:
        for key in [k for k in self.valid if k[0] in disks]:
            del self.valid[key]
        for key in [k for k in self.answered if k[0] in disks]:
            del self.answered[key]

    def _state_gone(self) -> None:
        """The state is lost: the evidence goes with it, and every entry still in place in
        recibos/ is read again, as new: the receipts in place give again what they say."""
        self._forget()
        self.receipt.update(self.placed)
        self.unread = {p.name for p in self.s.receipts.iterdir() if not p.name.startswith(".")}

    def _available(self, generation: str | None) -> bool:
        if generation is None or generation not in self.base.generations:
            return False
        return generation not in self.damaged or any(generation in h for h in self.holds.values())

    # -- the verifier ----------------------------------------------------------------------
    def _send(self, name: str, document: dict[str, Any]) -> None:
        """An entry put in recibos/: unread until a run that ends reads it."""
        self.s.send(name, document)
        self.seen[name] = identity_of(self.s.receipts / name)
        self.unread.add(name)

    def _look(self) -> None:
        """The directory as the verifier will find it, seen by the model itself, never in the
        state of the verifier: an entry put there by anyone else, or put in place again (a
        new file, also with the bytes and the time of the one before), is unread; a name no
        longer there is not read at all (E4C4-36)."""
        present = {
            path.name: identity_of(path)
            for path in self.s.receipts.iterdir()
            if not path.name.startswith(".")
        }
        self.seen = {name: seen for name, seen in self.seen.items() if name in present}
        self.unread &= set(present)
        for name, identity in present.items():
            if self.seen.get(name) != identity:
                self.seen[name] = identity
                self.unread.add(name)

    def _verify(self) -> None:
        """One run of the verifier with the fault chosen; the evidence the model gave counts
        only if the run ends, and only for the entries that run read. Which ones it read the
        model works out on its own (E4C4-36): a run reads, in the order of their names, the
        entries not read since they were last written, up to ``PER_RUN``; a run that does
        not end makes none of its reads durable; and a lost state makes every entry in
        recibos/ unread again."""
        fault, self.verifier_fault = self.verifier_fault, "none"
        self.tick += 1
        rows = len(self.base.status)
        state = self.s.base / "privado" / "estado.json"
        if fault == "lost" and state.exists():
            state.unlink()
            self._state_gone()
        elif fault == "broken" and state.exists():
            document = json.loads(state.read_text(encoding="utf-8"))
            document["pares"] = [document.get("pares")]
            state.write_text(json.dumps(document), encoding="utf-8")
            self._state_gone()
        elif fault == "junk":
            for k in range(externo.PER_RUN):
                self._send(f"basura_{self.t:04d}_{k}.json", {"tipo": "basura"})
        self._look()
        self.s.ops = FailingSave() if fault == "save" else Fast()
        self.base.lock_fails = fault == "lock"
        try:
            self.s.run()
        except (durable.PersistenceError, psycopg.errors.LockNotAvailable):
            self._rows(rows)  # its revocations are committed; its evidence does not count
            return
        finally:
            self.s.ops, self.base.lock_fails = Fast(), False
        read = set(sorted(self.unread)[: externo.PER_RUN])
        self.unread -= read
        for disk, (generation, right) in list(self.receipt.items()):
            if f"recibo_{disk}.json" in read:
                if right:
                    self.valid[disk, generation] = self.tick
                else:
                    self.valid.pop((disk, generation), None)
                del self.receipt[disk]
        for disk, generation in list(self.answer.items()):
            if f"respuesta_{disk}.json" in read:
                if (disk, generation) in self.valid:
                    self.answered[disk, generation] = self.tick
                del self.answer[disk]
        self._rows(rows)

    def archive_a_generation(self) -> None:
        if len(self.made) == len(GENERATIONS) or D in self.base.retired():
            return
        generation = GENERATIONS[len(self.made)]
        files = {}
        for n, table in enumerate(sorted(archiver.TABLES)):
            path = f"market/{D}/g{generation}/{table}.parquet"
            data = generation.encode() + bytes([n]) * (64 + n)
            (self.s.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.s.root / path).write_bytes(data)
            files[path] = data
        self.base.archive(generation, files)
        self.made.append(generation)

    def disk_copies(self, disk: str, generation: str) -> None:
        if generation in self.made and generation not in self.damaged:
            self.holds[disk].add(generation)

    def send_receipt(self, disk: str, generation: str, right: bool) -> None:
        if disk not in self.in_use or generation not in self.made:
            return
        right = right and generation in self.holds[disk]
        document = self.s.receipt(disk=disk, generation=generation)
        if not right:
            document["archivos"][0]["sha256"] = "0" * 64
        self._send(f"recibo_{disk}.json", document)
        self.receipt[disk] = self.placed[disk] = (generation, right)

    def send_answer(self, disk: str, wanted: str | None = None) -> None:
        """The PC answers one challenge of its disk for a generation it holds: ``wanted``
        if there is one for it, else the first by generation."""
        if disk not in self.in_use:
            return
        found = []
        for path in (self.s.base / "publico").glob("desafio_*.json"):
            challenge = json.loads(path.read_text(encoding="utf-8"))
            generation = challenge["generacion"]
            if challenge["disco"] == disk and generation in self.holds[disk]:
                found.append((generation != wanted, generation, path.name, challenge))
        if found:
            _, generation, _, challenge = min(found, key=lambda f: f[:3])
            self._send(f"respuesta_{disk}.json", self.s.answer(challenge))
            self.answer[disk] = generation

    def run_the_verifier(self, fault: str) -> None:
        self.verifier_fault = fault
        self._verify()

    def retire_a_disk(self, disk: str, save_fails: bool) -> None:
        if disk not in self.in_use:
            return
        self.tick += 1
        rows = len(self.base.status)
        self.s.ops = FailingSave() if save_fails else Fast()
        try:
            self.s.verifier().retire_disk(disk)
        except durable.PersistenceError:
            return  # its state still has it: in use, with its evidence
        finally:
            self.s.ops = Fast()
            self._rows(rows)
        self.in_use.discard(disk)
        self.receipt.pop(disk, None)
        self.answer.pop(disk, None)
        self._forget((disk,))

    def bring_a_disk_back(self, disk: str) -> None:
        self.in_use.add(disk)

    def prove(self, disk: str, generation: str) -> None:
        """A disk copies a generation and proves it: its receipt, a run, its answer and
        another run, without faults (the rules alone rarely reach that order)."""
        while generation not in self.made:
            made = len(self.made)
            self.archive_a_generation()
            if len(self.made) == made:
                return  # D is retired: nothing more is archived
        self.disk_copies(disk, generation)
        self.send_receipt(disk, generation, right=True)
        self._verify()
        self.send_answer(disk)
        self._verify()

    def accredit(self, generation: str) -> None:
        """An authentic result of the generation, and the eligibility."""
        self.restore(generation, "authentic")
        self.eligibility(with_the_verifier=False)

    # -- the results and the eligibility --------------------------------------------------
    def restore(self, generation: str, kind: str) -> None:
        if generation not in self.made:
            return
        identifier = f"{self.s.now:%Y%m%dT%H%M%SZ}-{next(self.number):08x}"
        whole = generation not in self.damaged
        document = {
            "formato": elegibilidad.RESULT_FORMAT,
            "id": identifier,
            "tipo": "integral",
            "estado": "completa" if whole else "fallida",
            "identidad": FOREIGN if kind == "foreign" else MAIN,
            "dias": {
                D.isoformat(): {
                    "estado": "cargado",
                    "fuente": "copia_de_dia" if kind == "day_copy" else "parquet",
                    "generacion": generation,
                }
            },
        }
        if kind == "partial":
            document["estado"] = "parcial"
        data = json.dumps(document).encode()
        path = self.results / f"{identifier}.json"
        path.write_bytes(data)
        self._mode(path, kind != "mode")
        if kind == "authentic" and whole:
            self.ledger[identifier] = (sha(data), D, generation)

    def _mode(self, path: Path, right: bool) -> None:
        if LINUX:
            path.chmod(self.mode if right else 0o644)
        elif not right:
            path.chmod(stat.S_IREAD)

    def lose_a_result(self, index: int) -> None:
        names = sorted(self.ledger)
        if names:
            (self.results / f"{names[index % len(names)]}.json").unlink(missing_ok=True)

    def rewrite_a_result(self, index: int) -> None:
        """Its producer writes it again, with other bytes: the new bytes are its own."""
        names = sorted(self.ledger)
        if not names:
            return
        name = names[index % len(names)]
        path = self.results / f"{name}.json"
        if not path.exists():
            return
        document = json.loads(path.read_bytes())
        document["reescrito"] = self.t
        data = json.dumps(document).encode()
        path.write_bytes(data)
        self._mode(path, True)
        self.ledger[name] = (sha(data), *self.ledger[name][1:])

    def damage_the_parquet(self, generation: str) -> None:
        if generation not in self.made:
            return
        path = sorted(self.base.generations[generation][1])[0]
        (self.s.root / path).write_bytes(b"damaged")
        self.damaged.add(generation)

    def eligibility(self, with_the_verifier: bool) -> None:
        before = dict(self.base.proofs)
        with contextlib.suppress(durable.PersistenceError, psycopg.errors.LockNotAvailable):
            elegibilidad.eligibility(
                lambda: self.base,  # type: ignore[arg-type,return-value]
                self._verify if with_the_verifier else (lambda: None),
                directory=self.results,
                recipients=KEYS,
                owner=self.owner,
                group=self.group,
            )
        for generation, proof in self.base.proofs.items():
            if generation in before:
                continue
            day = self.base.generations[generation][0]
            check(
                self.ledger.get(proof[0]) == (proof[1], day, generation),
                "I3",
                f"{generation}: {proof} is not an authentic result crediting it",
            )

    def compromised_call(self, generation: str, which: int | None = None) -> None:
        """kbot_archive calls the function with whatever it likes (point 3): a result that
        does not exist, or, with ``which``, a result file in place with its own bytes, of
        any kind and any generation."""
        if generation not in self.made:
            return
        result, digest = "falso", "0" * 64
        names = sorted(p.name for p in self.results.glob("*.json"))
        if which is not None and names:
            name = names[which % len(names)]
            result, digest = name[: -len(".json")], sha((self.results / name).read_bytes())
        with contextlib.suppress(psycopg.errors.RaiseException):
            self.base.execute(
                "SELECT market.make_eligible(%s, %s, %s)", (generation, result, digest)
            )

    # -- the copies, the deletions and the retirement --------------------------------------
    def _class_one(self) -> dict[date, dict[str, Any]]:
        if not (self.in_bucket and self.listing and (self.copies / DAY_COPY).exists()):
            return {}
        return {
            D: {
                "copia": DAY_COPY,
                "objeto": BUCKET_OBJECTS[0],
                "sha256": self.day_identities[0],
                "objeto_manifiesto": BUCKET_OBJECTS[1],
                "sha256_manifiesto": self.day_identities[1],
                "verificada": self.s.now.isoformat(),
            }
        }

    def copy(self, kind: str, fault: str) -> None:
        self.copy_fault = fault
        current = set(self.base.current_generations())
        retired = {day.isoformat() for day in self.base.retired()}

        def dies() -> None:
            raise local.BackupError("the dump dies")

        try:
            if kind == "previa":
                made = local.previa_copy(self.copies, self.folder / "r", now=self.s.now)
            else:
                made = local.hot_copy(
                    self.copies,
                    self.folder / "r",
                    now=self.s.now,
                    before_dump=dies if fault == "dies" else (lambda: None),
                    omit=self._class_one(),
                )
        except (local.BackupError, OSError, psycopg.OperationalError):
            return  # this hour's copy fails; the next one marks its run fallida
        finally:
            self.copy_fault = "none"
        # A retired day has no partitions: the copy lists it only as retired (E4C4-21), and
        # each day it leaves out, once.
        excluded = [entry["dia"] for entry in made.manifest["dias_excluidos"]]
        listed = {entry["dia"] for entry in made.manifest["dias_retirados"]}
        check(
            len(set(excluded)) == len(excluded) and not set(excluded) & retired,
            "I1",
            f"{made.path.name}: leaves out {excluded}, with {sorted(retired)} retired",
        )
        check(listed == retired, "I1", f"{made.path.name}: lists {listed} as retired")
        for entry in made.manifest["dias_excluidos"]:
            if entry["copia_de_dia"] is None:
                check(
                    entry["generacion"] in current,
                    "I5",
                    f"{made.path.name}: class 2 by {entry['generacion']}, not current",
                )
            else:
                check(kind != "previa", "I4", f"{made.path.name} depends on a day copy")
                if self.bucket_intention_at is not None:
                    check(
                        not set(local.class_one_objects(entry["copia_de_dia"]))
                        & self.base.bucket._named(),
                        "I5",
                        f"{made.path.name} fixes by class 1 a day copy with an intention",
                    )
        self.kept.append(made)

    def server_retention(self) -> None:
        eligible, current = local.server_knowledge("base")
        local.day_copies_retention(self.copies, self.base.server, eligible, current)

    def bucket_retention(self, delete: bool = True) -> None:
        """What kbot-upload decides for the day copy of the bucket (its own model is
        tests/unit/upload/test_borrados_model.py): its backups among the copies, all
        current, and the authorization of the base. Without ``delete`` the ``DELETE`` is
        lost: the intention stays pending, with the objects still in the bucket, and the
        next cycle deletes them first."""
        if self.bucket_pending is not None:
            self.in_bucket = False
            self.base.bucket.end(self.bucket_pending, "borrada")
            self.bucket_pending = None
            return
        if not self.in_bucket:
            return
        summaries = [
            retention.summary_of(c.manifest)
            for prefix in (local.HOT_PREFIX, local.PREVIA_PREFIX)
            for c in local.published(self.copies, prefix)
        ]
        eligible, current = local.server_knowledge("base")
        backups = retention.backups(DAY_COPY, D, summaries)
        if D not in eligible or not backups or not backups <= current:
            return
        intention = self.base.bucket.authorize(
            D, BUCKET_OBJECTS, self.day_identities, sorted(backups), retention.last_run(summaries)
        )
        if intention is not None:
            self.bucket_intention_at = self.t
            if delete:
                self.in_bucket = False
                self.base.bucket.end(intention, "borrada")
            else:
                self.bucket_pending = intention

    def retire(self) -> None:
        before = self.base.retired()
        retirada.retire(
            lambda: self.base,  # type: ignore[arg-type,return-value]
            results=self.results,
            recipients=KEYS,
            owner=self.owner,
            group=self.group,
            root=self.s.root,
        )
        for day, generation in self.base.retired().items():
            if day in before:
                continue
            result, digest = self.base.proofs[generation]
            path = self.results / f"{result}.json"
            check(
                path.exists() and sha(path.read_bytes()) == digest,
                "I2",
                f"{day}: its proof {result} is not in place with its bytes",
            )
            check(
                self.ledger.get(result) == (digest, day, generation),
                "I2",
                f"{day}: {result} is not an authentic result crediting {generation}",
            )
            check(
                generation not in self.damaged,
                "I2",
                f"{day}: the Parquet of {generation} is not whole",
            )
            check(
                self.base.last_status(generation) is True, "I2", f"{day}: {generation} not current"
            )

    # -- the oracle after every step ------------------------------------------------------
    @invariant()
    def every_copy_restores_and_every_eligible_row_has_its_proof(self) -> None:
        if not hasattr(self, "base"):
            return
        for generation in self.base.eligible_at:
            check(generation in self.base.proofs, "I3", f"{generation} eligible without proof")
        server_copy = all((self.copies / o).is_file() for o in local.server_objects(DAY_COPY))
        for made in self.kept:
            for entry in made.manifest["dias_excluidos"]:
                generation = entry["generacion"]
                if entry["copia_de_dia"] is None:
                    check(
                        self._available(generation),
                        "I1",
                        f"{made.path.name}: {generation} is not anywhere",
                    )
                else:
                    check(
                        server_copy or self.in_bucket or self._available(generation),
                        "I1",
                        f"{made.path.name}: neither the day copy nor {generation}",
                    )

    # -- the recovery ------------------------------------------------------------------------
    def _recover(self) -> None:
        """The faults stop, the verifier reads what is pending and the disks in use prove
        what they hold: each generation held whole by a disk in use becomes current."""
        if not hasattr(self, "base"):
            return
        wanted = {g for disk in self.in_use for g in self.holds[disk] if g not in self.damaged}
        # First the verifier works through what is pending, a quota per run: after a lost
        # state every entry in recibos/ is read again, and the receipts sort after the junk.
        # As many runs as the entries in the directory not yet read need (E4C4-36).
        self._look()
        for _ in range(-(-len(self.unread) // externo.PER_RUN)):
            with self.watched():
                self._step()
                self._verify()
        for _ in range(3):
            for disk in sorted(self.in_use):
                for generation in sorted(self.holds[disk] - self.damaged):
                    with self.watched():
                        self._step()
                        self.send_receipt(disk, generation, right=True)
                        self._verify()
                    with self.watched():
                        self._step()
                        self.send_answer(disk, generation)
                        self._verify()
        for generation in sorted(wanted):
            check(
                self.base.last_status(generation) is True, "R", f"{generation} is not current again"
            )

    # -- the rules -----------------------------------------------------------------------------
    def act(self, action: Callable[..., None], *args: Any) -> None:
        with self.watched():
            self._step()
            action(*args)

    @initialize(phase=st.sampled_from(PHASES))
    def a_start(self, phase: str) -> None:
        """From cold, or from a healthy phase of the protocol: G1 proved by the first disk,
        also accredited, also left out by a hot copy."""
        if phase == "cold":
            return
        self.act(self.prove, DISK, GENERATIONS[0])
        if phase != "proved":
            self.act(self.accredit, GENERATIONS[0])
        if phase == "copied":
            self.act(self.copy, "caliente", "none")

    @rule()
    def a_generation(self) -> None:
        self.act(self.archive_a_generation)

    @rule(disk=st.sampled_from(DISKS), k=st.integers(0, 2))
    def a_disk_copies(self, disk: str, k: int) -> None:
        self.act(self.disk_copies, disk, GENERATIONS[k])

    @rule(disk=st.sampled_from(DISKS), k=st.integers(0, 2), right=st.booleans())
    def a_receipt(self, disk: str, k: int, right: bool) -> None:
        self.act(self.send_receipt, disk, GENERATIONS[k], right)

    @rule(disk=st.sampled_from(DISKS))
    def an_answer(self, disk: str) -> None:
        self.act(self.send_answer, disk)

    @rule(fault=st.sampled_from(VERIFIER_FAULTS))
    def the_verifier(self, fault: str) -> None:
        self.act(self.run_the_verifier, fault)

    @rule(disk=st.sampled_from(DISKS), save_fails=st.booleans())
    def a_retirement_of_a_disk(self, disk: str, save_fails: bool) -> None:
        self.act(self.retire_a_disk, disk, save_fails)

    @rule(disk=st.sampled_from(DISKS))
    def a_disk_back(self, disk: str) -> None:
        self.act(self.bring_a_disk_back, disk)

    @rule(disk=st.sampled_from(DISKS), k=st.integers(0, 2))
    def a_disk_proves_a_generation(self, disk: str, k: int) -> None:
        self.act(self.prove, disk, GENERATIONS[k])

    @rule(k=st.integers(0, 2))
    def an_accreditation(self, k: int) -> None:
        self.act(self.accredit, GENERATIONS[k])

    @rule(k=st.integers(0, 2), kind=st.sampled_from(RESULT_KINDS))
    def a_result(self, k: int, kind: str) -> None:
        self.act(self.restore, GENERATIONS[k], kind)

    @rule(index=st.integers(0, 5))
    def a_result_lost(self, index: int) -> None:
        self.act(self.lose_a_result, index)

    @rule(index=st.integers(0, 5))
    def a_result_rewritten(self, index: int) -> None:
        self.act(self.rewrite_a_result, index)

    @rule(k=st.integers(0, 2))
    def a_parquet_damaged(self, k: int) -> None:
        self.act(self.damage_the_parquet, GENERATIONS[k])

    @rule(with_the_verifier=st.booleans())
    def the_eligibility(self, with_the_verifier: bool) -> None:
        self.act(self.eligibility, with_the_verifier)

    @rule(k=st.integers(0, 2), which=st.none() | st.integers(0, 5))
    def a_compromised_call(self, k: int, which: int | None = None) -> None:
        self.act(self.compromised_call, GENERATIONS[k], which)

    @rule(kind=st.sampled_from(["caliente", "previa"]), fault=st.sampled_from(COPY_FAULTS))
    def a_copy(self, kind: str, fault: str) -> None:
        self.act(self.copy, kind, fault)

    @rule()
    def the_listing_is_lost_or_back(self) -> None:
        self.listing = not self.listing

    @rule()
    def the_server_retention(self) -> None:
        self.act(self.server_retention)

    @rule(delete=st.booleans())
    def the_bucket_retention(self, delete: bool = True) -> None:
        self.act(self.bucket_retention, delete)

    @rule()
    def the_retirement(self) -> None:
        self.act(self.retire)


Joint.TestCase.settings = settings(
    max_examples=int(os.environ.get("KBOT_JOINT_EXAMPLES", "60")),
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
test_the_joint_model = Joint.TestCase


# -- the fixed traces ---------------------------------------------------------------------------
@contextlib.contextmanager
def play(steps: list[tuple[str, tuple[Any, ...]]]) -> Iterator[Joint]:
    """The steps with the oracle after each, then what the test checks, then the
    recovery."""
    machine = Joint()
    try:
        for name, args in steps:
            getattr(machine, name)(*args)
            machine.every_copy_restores_and_every_eligible_row_has_its_proof()
        yield machine
    except BaseException:
        machine.patches.close()
        machine.remove()
        raise
    machine.teardown()


G1, G2, G3 = GENERATIONS
PROVE_G1 = [
    ("a_generation", ()),
    ("a_disk_copies", (DISK, 0)),
    ("a_receipt", (DISK, 0, True)),
    ("the_verifier", ("none",)),
    ("an_answer", (DISK,)),
    ("the_verifier", ("none",)),
]
ACCREDIT_G1 = [*PROVE_G1, ("a_result", (0, "authentic")), ("the_eligibility", (False,))]
TRACES = {
    # E4C4-30: the false is committed, the save fails, entries fill the next run.
    "a revocation is not undone by the entries ahead": [
        *PROVE_G1,
        ("a_receipt", (DISK, 0, False)),
        ("the_verifier", ("save",)),
        ("the_verifier", ("junk",)),
    ],
    # E4C4-30: the retirement of the disk commits its false and its save fails.
    "a retirement whose save fails is not undone": [
        *PROVE_G1,
        ("a_retirement_of_a_disk", (DISK, True)),
        ("the_verifier", ("none",)),
    ],
    # E4C4-32: a state with its marker and not its structure.
    "a broken state counts as lost": [*PROVE_G1, ("the_verifier", ("broken",))],
    "a lost proof stops the retirement": [
        *ACCREDIT_G1,
        ("a_result_lost", (0,)),
        ("the_retirement", ()),
    ],
    "a rewritten proof stops the retirement": [
        *ACCREDIT_G1,
        ("a_result_rewritten", (0,)),
        ("the_retirement", ()),
    ],
    "a damaged Parquet stops the retirement": [
        *ACCREDIT_G1,
        ("a_parquet_damaged", (0,)),
        ("the_retirement", ()),
    ],
    "results that are not authentic credit nothing": [
        *PROVE_G1,
        *[("a_result", (0, kind)) for kind in RESULT_KINDS if kind != "authentic"],
        ("the_eligibility", (True,)),
        ("the_retirement", ()),
    ],
    "a compromised call retires nothing": [
        *PROVE_G1,
        ("a_compromised_call", (0,)),
        ("a_copy", ("caliente", "none")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
        ("the_retirement", ()),
    ],
    # Point 3: a result in place with its own bytes, authentic, that loads D from its day copy.
    "a compromised call with a result that does not credit it retires nothing": [
        *PROVE_G1,
        ("a_result", (0, "day_copy")),
        ("a_compromised_call", (0, 0)),
        ("the_retirement", ()),
    ],
    "two generations, the first revoked": [
        *ACCREDIT_G1,
        ("a_copy", ("caliente", "none")),
        ("a_generation", ()),
        ("a_disk_copies", (OTHER, 1)),
        ("a_receipt", (OTHER, 1, True)),
        ("the_verifier", ("none",)),
        ("an_answer", (OTHER,)),
        ("the_verifier", ("none",)),
        ("a_result", (1, "authentic")),
        ("the_eligibility", (True,)),
        ("a_retirement_of_a_disk", (DISK, False)),
        ("a_copy", ("caliente", "none")),
        ("a_copy", ("previa", "none")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
        ("the_retirement", ()),
    ],
    "the lost ends of the copies": [
        *ACCREDIT_G1,
        ("a_copy", ("caliente", "end_lost")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
        ("a_copy", ("caliente", "publication_lost")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
        ("a_copy", ("caliente", "dies")),
        ("a_copy", ("caliente", "none")),
        ("the_server_retention", ()),
    ],
    # E4C4-28: the DELETE is lost, so the day copy is still in the bucket and listed; then
    # G1 is revoked, so D is no longer left out by class 2 and class 1 is on offer.
    "a copy after the intention of the bucket": [
        *ACCREDIT_G1,
        ("a_copy", ("caliente", "none")),
        ("the_bucket_retention", (False,)),
        ("a_retirement_of_a_disk", (DISK, False)),
        ("a_copy", ("caliente", "none")),
        ("the_bucket_retention", ()),
        ("a_copy", ("caliente", "none")),
    ],
    # E4C4-25: the first copy leaves D out by class 1 before D has a generation.
    "a copy by class 1 without a generation keeps the day copy": [
        ("a_copy", ("caliente", "none")),
        *ACCREDIT_G1,
        ("a_copy", ("caliente", "none")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
    ],
    # E4C4-36: the first copy fixes D by class 1 with G2, which never becomes current; G1 is
    # accredited later and the next copy leaves D out by class 2 with G1. The first copy
    # still needs G2 or the day copy.
    "a copy by class 1 with a generation not current keeps the day copy": [
        ("a_generation", ()),
        ("a_generation", ()),
        ("a_copy", ("caliente", "none")),
        *ACCREDIT_G1[1:],
        ("a_copy", ("caliente", "none")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
    ],
    # E4C4-21: retired while its day copy is still in the bucket.
    "a retired day is only retired in the copies": [
        *ACCREDIT_G1,
        ("the_retirement", ()),
        ("a_copy", ("caliente", "none")),
        ("a_copy", ("previa", "none")),
    ],
    "the whole sequence": [
        *ACCREDIT_G1,
        ("a_copy", ("caliente", "none")),
        ("the_server_retention", ()),
        ("the_bucket_retention", ()),
        ("the_retirement", ()),
        ("a_copy", ("caliente", "none")),
        ("a_copy", ("previa", "none")),
    ],
}


@pytest.mark.parametrize("name", sorted(TRACES))
def test_the_traces(name: str) -> None:
    with play(TRACES[name]) as machine:
        if name == "the whole sequence":
            assert machine.base.retired() == {D: G1}
            assert not (machine.copies / DAY_COPY).exists() and not machine.in_bucket
            retired = machine.kept[-1].manifest["dias_retirados"]
            assert [e["dia"] for e in retired] == [D.isoformat()]
        if name.endswith("stops the retirement") or name.startswith(("results", "a compromised")):
            assert machine.base.retired() == {}
        if name == "two generations, the first revoked":
            assert machine.base.retired() == {D: G2}
        if name == "a copy by class 1 without a generation keeps the day copy":
            first = machine.kept[0].manifest["dias_excluidos"]
            assert [(e["dia"], e["generacion"]) for e in first] == [(D.isoformat(), None)]
            assert machine.in_bucket and (machine.copies / DAY_COPY).exists()
        if name == "a retired day is only retired in the copies":
            assert machine.base.retired() == {D: G1} and machine.in_bucket
            assert machine.kept[-2].manifest["clase"] == "caliente"
        if name == "a copy after the intention of the bucket":
            assert machine.bucket_intention_at is not None and not machine.in_bucket
            assert len(machine.kept) == 3 and machine.kept[1].manifest["dias_excluidos"] == []
        if name == "a copy by class 1 with a generation not current keeps the day copy":
            first, second = (m.manifest["dias_excluidos"] for m in machine.kept)
            assert [(e["generacion"], e["copia_de_dia"] is None) for e in first] == [(G2, False)]
            assert [(e["generacion"], e["copia_de_dia"] is None) for e in second] == [(G1, True)]
            assert machine.in_bucket and (machine.copies / DAY_COPY).exists()


# -- the oracle itself (E4C4-36) ---------------------------------------------------------------
# What a wrong component could write, injected where it would write it: each is caught by its
# rule, and what follows legitimately, with the recovery, still passes.
@contextlib.contextmanager
def alone() -> Iterator[Joint]:
    machine = Joint()
    try:
        yield machine
    except BaseException:
        machine.patches.close()
        machine.remove()
        raise
    machine.teardown()


def test_v_does_not_count_a_receipt_the_run_did_not_read() -> None:
    """A false committed by a retirement of the disk whose save fails, more entries ahead
    than a run reads and a right receipt behind them: the run does not read the receipt,
    so a true written then breaks V. Read in the next run, with its answer, it is evidence."""
    with alone() as m:
        m.prove(DISK, G1)
        m.retire_a_disk(DISK, save_fails=True)
        assert m.base.last_status(G1) is False
        for n in range(externo.PER_RUN + 1):
            m.s.send(f"aaa_{n}.json", {"tipo": "basura"})  # not by the model: it sees them
        m.send_receipt(DISK, G1, right=True)
        m._verify()
        assert f"recibo_{DISK}.json" in m.unread and not m._evidence(G1)
        rows = len(m.base.status)
        m.base.status.append((G1, True, m.base.status[-1][2]))  # a wrong reconciliation
        with pytest.raises(Oracle, match=r"^V: "):
            m._rows(rows)
        del m.base.status[rows:]
        with m.watched():
            m._verify()
            assert f"recibo_{DISK}.json" not in m.unread and (DISK, G1) in m.valid
            m.send_answer(DISK, G1)
            m._verify()
        assert m.base.last_status(G1) is True


@contextlib.contextmanager
def reads(names: list[str]) -> Iterator[None]:
    """The names the verifier reads in the run, only to check what the test says of them:
    the oracle never sees them."""
    original = externo.Verifier._one

    def one(self: externo.Verifier, conn: Any, name: str, *args: Any) -> None:
        names.append(name)
        original(self, conn, name, *args)

    with mock.patch.object(externo.Verifier, "_one", one):
        yield


@pytest.mark.parametrize("how", ["renamed with its bytes and time", "made again", "new bytes"])
def test_v_does_not_count_a_receipt_behind_entries_put_in_place_again(how: str) -> None:
    """Entries read once and then put in place again by someone else, as the PC publishes
    (a new file renamed over the name, with the bytes and the time of the one before), made
    again after being deleted, or with new bytes: each is a new entry, read before the
    receipt behind it. So a true then breaks V; the next runs read the receipt and its
    answer, and the true is evidence (E4C4-36)."""
    with alone() as m:
        m.prove(DISK, G1)
        m.retire_a_disk(DISK, save_fails=True)
        names = [f"aaa_{n}.json" for n in range(externo.PER_RUN)]
        for name in names:
            m.s.send(name, {"tipo": "basura"})
        m._verify()
        assert not m.unread and not m._evidence(G1)
        for name in names:
            path = m.s.receipts / name
            data, info = path.read_bytes(), path.stat()
            if how == "renamed with its bytes and time":
                temporary = path.with_name(f".{name}")
                temporary.write_bytes(data)
                os.utime(temporary, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.replace(temporary, path)
            elif how == "made again":
                path.unlink()
                path.write_bytes(data)
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            else:
                path.write_bytes(data + b" ")
        m.send_receipt(DISK, G1, right=True)
        read: list[str] = []
        with reads(read):
            m._verify()
        assert read == names and f"recibo_{DISK}.json" in m.unread and not m._evidence(G1)
        rows = len(m.base.status)
        m.base.status.append((G1, True, m.base.status[-1][2]))  # a wrong reconciliation
        with pytest.raises(Oracle, match=r"^V: "):
            m._rows(rows)
        del m.base.status[rows:]
        with m.watched():
            m._verify()
            m.send_answer(DISK, G1)
            m._verify()
        assert m.base.last_status(G1) is True


@pytest.mark.parametrize("by_the_model", [True, False])
def test_v_counts_the_answer_read_when_the_entries_before_it_are_gone(by_the_model: bool) -> None:
    """Entries put before a right answer and deleted before the run: the verifier does not
    find them, so the run reads the answer and writes the true, and V accepts it."""
    with alone() as m:
        m.prove(DISK, G1)
        m.retire_a_disk(DISK, save_fails=True)
        m._verify()  # the pair, proved before the false, gets a new challenge
        assert m.base.last_status(G1) is False
        m.send_answer(DISK, G1)
        for n in range(externo.PER_RUN):
            name = f"aaa_{n}.json"
            if by_the_model:
                m._send(name, {"tipo": "basura"})
            else:
                m.s.send(name, {"tipo": "basura"})
            (m.s.receipts / name).unlink()
        read: list[str] = []
        with reads(read), m.watched():
            m._verify()
        assert f"respuesta_{DISK}.json" in read and m.base.last_status(G1) is True


def test_i5_sees_a_new_intention_of_one_destination_after_one_of_the_other() -> None:
    """An intention of the bucket already there and a new one of the server, for a
    generation that is not current: I5 reads each queue from its own cursor."""
    with alone() as m:
        m.prove(DISK, G1)

        def intention(number: int, generation: str) -> dict[str, Any]:
            return {
                "id": number,
                "day": D,
                "objects": [],
                "identities": [],
                "generations": [generation],
                "last_run": m.base.last_published(),
            }

        m.base.bucket.intentions.append(intention(1, G1))
        with pytest.raises(Oracle, match=rf"^I5: .*{G2} not current"), m.watched():
            m.base.server.intentions.append(intention(1, G2))
        with m.watched():
            m.base.server.intentions.append(intention(2, G1))


def test_i5_needs_every_backup_the_copies_kept_need() -> None:
    """A hot copy fixes D by class 1 with G2 before anything is eligible; G1 is accredited
    and G2 never becomes current. A request that presents only G1 breaks I5: the copy kept
    still needs G2. The retention itself asks nothing then, and once G2 is current it
    deletes the day copy of the server."""
    with alone() as m:
        m.archive_a_generation()
        m.archive_a_generation()
        m.copy("caliente", "none")
        [entry] = m.kept[0].manifest["dias_excluidos"]
        assert entry["generacion"] == G2 and entry["copia_de_dia"] is not None
        m.prove(DISK, G1)
        m.accredit(G1)
        assert m.base.last_status(G1) is True and m.base.last_status(G2) is not True
        objects = local.server_objects(DAY_COPY)
        with pytest.raises(Oracle, match=rf"^I5: .*{G2} not current"), m.watched():
            m.base.server.authorize(D, objects, m.day_identities, [G1], m.base.last_published())
        m.base.server.intentions.clear()
        with m.watched():
            m.server_retention()
        assert m.base.server.intentions == []
        m.prove(OTHER, G2)
        with m.watched():
            m.server_retention()
        assert [i["generations"] for i in m.base.server.intentions] == [[G2]]
