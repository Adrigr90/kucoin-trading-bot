"""The external disk under random combinations of faults (02 §13.1, point 4, E4c-3; the
rules of 30 Nov 2026, completed after the fourteenth review: E4C3-22 to E4C3-25).

A Hypothesis state machine drives the real verifier and a model of the protocol of
tools/pc/sincronizar.ps1 (the real script runs in tests/unit/pc and tests/db) over three
disks, at most two in use, each with its own bytes: its copy of the archive, its copies of
the backups, its state and its cache of fingerprints. The server archives a second
generation at some point, makes new copies (hot copies that fix several day copies) and
drops old ones as its retention does, and may make a day copy again with another identity.
A sequence starts cold or from a healthy phase of the protocol. The rules are checked at
the very moment each thing happens: each confirmation and save of the state, each
publication, each read and each file the PC puts in place. At the end of every sequence the
faults stop and the recovery is required (R3), within a number of visits and runs fixed by
the work that is pending.

The rules:

- R1. Every public file is written from a state confirmed durable before the write, and
  says exactly what that state says: each challenge with its content, the counter, the SHA
  and the nonce of each disk in discos.json, the acknowledgements of procesados.json and
  the disks of generaciones.json. Once an announcement ends, the challenges published are
  exactly the pending ones. A file left by an earlier announcement stays legitimate after a
  partial failure; nothing else ever writes them (E4C3-09 and its residual, E4C3-22).
- R2. The counter of accepted observations of a disk never goes back, not even across its
  retirement, and its point is exactly the one of the observation the PC put in place with
  that number: the same bytes (SHA-256) and the same copy (E4C3-10, E4C3-16, E4C3-21).
- R3. Once the faults stop, within the visits and runs that the pending work needs: no PC
  is blocked; every disk in use is admitted, with its pair valid and verified now, its last
  observation read and accepted, its point the newest hot copy its bytes can restore (or
  none) and no request left open; every file of recibos/ is processed as it stands and none
  is unreadable; and the public files are those of the saved state (E4C3-10, E4C3-16,
  E4C3-17, E4C3-20, E4C3-21, E4C3-23).
- R4. The PC never puts in place an observation with a number the server has accepted,
  even privately and unpublished, nor while a request of resynchronization of its disk
  stands open in recibos/: the closing goes before every observation (E4C3-16).
- R5. The attempts of every run that reaches its reads, failed ones included, are exactly
  these, in this order and never more than READS: in name order, the files of recibos/ that
  are new or changed since processed and not known unreadable (once the run admits a disk,
  also what was refused only for the lack of room); then, with the reads left over, the
  known unreadable ones, the longest waiting first and those that failed in this very run
  last. So a readable file waits only for the files ahead of it in that order, whatever lies
  unreadable before it, and a visit that does not change it changes nothing of that
  (E4C3-13, E4C3-20, E4C3-24, E4C3-28).
- R6. What the PC sends states what its disk holds, checked on the very bytes about to go in
  place against a witness built apart from the PC's own code: each receipt, the files of the
  generation on the disk with their sizes and SHA-256; each answer, the hashes of the bytes
  at the offsets asked, and only for a generation the disk holds entire; each observation,
  the newest hot copy the disk can restore, with the identity of the register, its manifest
  as it is on the disk and exactly the day copies that manifest fixes. In a full check that
  is the truth of the bytes, whatever the PC's cache says; between full checks a file whose
  size and time have not changed may be taken for any content it had under them, as the
  cache allows, by the model's own record of those contents, which forgets the older ones
  as soon as a full check sends its observation (a change that keeps both is caught by the
  next full check). At the start of every visit: a full check begun and not ended with its
  fingerprints saved makes this visit full, so the first ordinary visit after it never
  trusts the cache (E4C3-32). The server holds a pair
  valid only from a receipt of a disk that held that generation entire (E4C3-01, E4C3-02,
  E4C3-25, E4C3-27).
- R7. A retired disk is admitted again only by a receipt that was not in recibos/ when it was
  retired and that its PC put in place afterwards: the very receipt that admits it, by its
  identity, against a fence taken apart from the verifier's own barrier; a retirement in
  place whose last fsync failed keeps its fence from the state that confirms it. Its counter
  goes on from where it was (E4C3-12, E4C3-16, E4C3-19, E4C3-25, E4C3-26).
- R8. The server answers a request of resynchronization only when the last observation of
  that disk is settled: read and processed as it stands, or gone (E4C3-21).

The faults: on the PC, the loss of its state or of its cache, a failed download of each of
its references and of its challenges, downloads that fail or come corrupted (the copies are
assembled whole or not at all), a cut while placing what it downloaded, a cut at any command
of the batch (also inside a put, after emptying its target), a cut before saving its cache
or between its cache and its last state, and the visit of a PC that lost its state and its
references; on
the disk, a changed byte (seen by size and time, or not) in the archive or in a copy, also
drawn on its own among the files whose fingerprint the PC keeps (silent corruption, the
reason for the full check), a file cut short, and a lost file or copy; on
the server, a failure at each step of making its state durable, either in the confirmation
of the state it loads or in its save, in a run or in a retirement, a failure to publish each public
file, read errors (EIO) on any file of recibos/, files that are not the PC's piling up ahead
in the queue, and the observation or the request of a disk lost or emptied; and the owner
retiring a disk, bringing one back, or plugging in a third one before retiring another.

Besides the random combinations, composite actions prepare the long chains that regressions
of the reviews need (the reviewer's table, fourteenth review): an observation stuck while
its PC asks for a resynchronization (E4C3-21), a request left open whose download fails
(E4C3-16, the closing), a counter far ahead of what the PC can see, by numbers reserved in
cut visits or by failed downloads (E4C3-16, the number), a disk that loses its point
(E4C3-10), and an older hot copy damaged behind a newer one that a full check finds first
(E4C3-32); unreadable files filling the reads (E4C3-20) are a fault of their own. Fixed
traces of the same model run those chains always, and the retirement with receipts of mixed
age (E4C3-26), the retirement in place without its last fsync (E4C3-31) and the full check
that cannot save its cache, then an ordinary visit (E4C3-32) (``test_trace_*``). Further
tests check that R5, R6 and R7 fail on what they must: reads over the budget or out of
order, each wrong payload at its first send, a full check that trusts the cache, a cache
that keeps an older fingerprint across a full check, and an old receipt that admits a
retired disk. The identity of the files across a remount stays in
its own test (E4C3-19, test_externo.py): it is a property of the file system on the server.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import functools
import hashlib
import itertools
import json
import math
import os
import shutil
import tempfile
import types
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.control import currently_in_test_context
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from kbot.archive import externo
from kbot.upload import durable
from tests.unit.archive.test_externo import GENERATION, Setup

DISKS = ("d" * 32, "e" * 32, "f" * 32)  # d and e in use at first; f is the spare one
READS = 4  # the reads of each run: enough for the protocol, while the junk fills the queue
JUNK = tuple(f"basura_{n:02d}.json" for n in range(8))  # sorted before every file of the PC
SECOND = str(uuid.UUID("2c8e7a10-5f3b-4c2d-8e9f-0a1b2c3d4e5f"))  # archived later, maybe
RECEIPT = f"recibo_{GENERATION}.json"  # one name for every disk, as in the script
PUBLIC = ("discos.json", "procesados.json", "generaciones.json", "desafio")
# A failure of one step of the durable write of the private state, at its first or second
# call in a run or a retirement: the confirmation of the state loaded fsyncs the file and
# its directory (first call), the save writes, fsyncs, renames and fsyncs again.
STEPS: tuple[tuple[str, int] | None, ...] = (
    None,
    ("write", 1),
    ("rename", 1),
    ("fsync_file", 1),
    ("fsync_file", 2),
    ("fsync_directory", 1),
    ("fsync_directory", 2),
)
ROUNDS = 3  # the recovery: see ExternalDisk.recover


def point_name(disk: str) -> str:
    return f"recibo_punto_{disk}.json"


def request_name(disk: str) -> str:
    return f"resincronizar_{disk}.json"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dumps(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def note(text: str) -> None:
    """What a sequence reached, for --hypothesis-show-statistics; nothing in a fixed trace."""
    if currently_in_test_context():
        event(text)


# -- the faults ---------------------------------------------------------------------------
# Each sequence enables a few kinds and uses those often (swarm testing): rare combinations
# of the same few faults come up far more than with all of them drawn at once.
KINDS = (
    "eio",
    "unpublished",
    "fail_get",
    "downloads",
    "state_loss",
    "cache_loss",
    "cut",
    "persist",
    "obs_damaged",
    "disk_damage",
    "junk",
    "retire",
    "stuck_resync",
    "counter_ahead",
    "request_open",
    "point_lost",
    "remade",
    "older_damaged",
)
LASTING = ("eio", "unpublished", "fail_get", "downloads")  # they last until switched off


@contextlib.contextmanager
def unreadable(names: frozenset[str]) -> Iterator[None]:
    """open and lstat of these files of recibos/ fail with EIO."""
    real_open, real_lstat = os.open, os.lstat

    def opening(path: Any, *args: Any, **kwargs: Any) -> int:
        if Path(path).name in names:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real_open(path, *args, **kwargs)

    def lstating(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).name in names:
            raise OSError(errno.EIO, "Input/output error", str(path))
        return real_lstat(path, *args, **kwargs)

    with (
        mock.patch.object(externo.os, "open", opening),
        mock.patch.object(externo.os, "lstat", lstating),
    ):
        yield


@contextlib.contextmanager
def unpublishable(kinds: frozenset[str]) -> Iterator[None]:
    """The public files of these kinds cannot be written."""
    real = durable.write_json

    def writing(path: Path, value: Any, ops: durable.FileOps = durable.REAL) -> None:
        if "publico" in path.parts and any(path.name.startswith(k) for k in kinds):
            raise durable.PersistenceError(f"{path}: cannot be published")
        real(path, value, ops)

    with mock.patch.object(durable, "write_json", writing):
        yield


class Fast(durable.FileOps):
    """The durable writes in their order, without the fsyncs: the model needs the order."""

    def fsync_file(self, path: Path) -> None:
        return None

    def fsync_directory(self, directory: Path) -> None:
        return None


class Faulty(Fast):
    """One step of the durable write of the private state fails at one of its calls: the
    confirmation at the start and the save at the end are told apart."""

    def __init__(self, fault: tuple[str, int]) -> None:
        self.step, self.occurrence = fault
        self.calls = 0

    def _fails(self, step: str, path: Path) -> None:
        if step == self.step and "privado" in path.parts:
            self.calls += 1
            if self.calls == self.occurrence:
                raise OSError(errno.EIO, "Input/output error", str(path))

    def write(self, path: Path, data: bytes) -> None:
        self._fails("write", path)
        super().write(path, data)

    def fsync_file(self, path: Path) -> None:
        self._fails("fsync_file", path)

    def rename(self, source: Path, target: Path) -> None:
        self._fails("rename", target)
        super().rename(source, target)

    def fsync_directory(self, directory: Path) -> None:
        self._fails("fsync_directory", directory / "estado.json")


# -- the copies of the server -------------------------------------------------------------
def day_copy(k: int) -> str:
    return f"dia-2026-11-{k:02d}"


def hot_copy(k: int) -> str:
    return f"caliente-202611{k:02d}T004000Z"


class Catalog:
    """The copies of the server: its register, append-only, and what copias/ still holds.
    Each new day brings the day copy of the day just sealed and a hot copy that fixes the
    day copies of the last two sealed days (none on the first day). The server keeps the hot
    copies of its last two days and every day copy they fix. A day copy can be made again
    with the same name and another identity, as E4c-2 allows: the hot copies made after it
    fix the new one, and the server then holds only the new one."""

    def __init__(self, s: Setup) -> None:
        self.s = s
        self.day = 0
        self.present: dict[str, tuple[bytes, bytes]] = {}
        self.register: dict[str, tuple[str, str]] = {}  # name -> (dump, manifest) SHA-256
        self.fixes: dict[str, list[str]] = {}  # hot copy -> the day copies it fixes
        self.variants = 0
        self.new_day()

    def _add(self, name: str, dump: bytes, manifest: bytes) -> None:
        entry = {
            "copia": name,
            "sha256_claro": "c" * 64,
            "sha256_cifrado": sha(dump),
            "sha256_manifiesto": sha(manifest),
        }
        with (self.s.copies / externo.REGISTER).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        self.register[name] = (sha(dump), sha(manifest))
        self.present[name] = (dump, manifest)

    def _day_copy(self, name: str) -> None:
        self.variants += 1
        manifest = json.dumps({"nombre": name, "variante": self.variants}, indent=1).encode()
        self._add(name, f"day {name} {self.variants} ".encode() * 9, manifest)

    def new_day(self) -> None:
        self.day += 1
        if self.day > 1:
            self._day_copy(day_copy(self.day - 1))
        fixed = [day_copy(k) for k in range(max(1, self.day - 2), self.day)]
        hot = hot_copy(self.day)
        manifest = json.dumps(
            {
                "nombre": hot,
                "dias_excluidos": [
                    {
                        "dia": f"2026-11-{name[-2:]}",
                        "copia_de_dia": {
                            "copia": name,
                            "sha256": self.register[name][0],
                            "sha256_manifiesto": self.register[name][1],
                        },
                        "generacion": GENERATION,
                    }
                    for name in fixed
                ],
            },
            indent=1,
        ).encode()
        self._add(hot, f"hot {hot} ".encode() * 9, manifest)
        self.fixes[hot] = fixed
        kept = {hot_copy(k) for k in (self.day - 1, self.day) if k >= 1}
        kept |= {name for h in kept for name in self.fixes[h]}
        for name in [n for n in self.present if n not in kept]:
            del self.present[name]

    def remake_a_day_copy(self) -> bool:
        days = sorted(n for n in self.present if n.startswith("dia-"))
        if not days:
            return False
        self._day_copy(days[-1])
        return True


# -- the bytes of a disk, and what they can restore -----------------------------------------
@dataclass
class File:
    data: bytes
    version: int  # changes with every write that changes its size or time
    # The SHA-256 of every content the file had under its present size and time: what the
    # cache of the script may legitimately still say of it, apart from the cache itself.
    under_stamp: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.under_stamp:
            self.under_stamp = (sha(self.data),)

    def stamp(self) -> tuple[int, int]:
        return (len(self.data), self.version)


def folders(files: Mapping[str, File]) -> set[str]:
    return {key.split("/")[1] for key in files if key.startswith("copias/")}


def holding(
    files: Mapping[str, File], digest: Callable[[str], str], name: str, identity: tuple[str, str]
) -> str | None:
    """The folder of the disk that holds the copy ``name`` with exactly that identity."""
    for folder in sorted(folders(files)):
        if folder != name and not folder.startswith(name + "~"):
            continue
        dump, manifest = f"copias/{folder}/volcado.age", f"copias/{folder}/manifiesto.json"
        if dump in files and manifest in files and (digest(dump), digest(manifest)) == identity:
            return folder
    return None


def restorable(
    files: Mapping[str, File], digest: Callable[[str], str], register: Mapping[str, tuple[str, str]]
) -> str | None:
    """The newest hot copy the disk can restore on its own: its dump and manifest with the
    identity of the register, and every day copy its manifest fixes with exactly that
    identity. Written apart from the PC's own search, as the oracle of R6 and R3."""
    found = []
    for name, identity in register.items():
        if not name.startswith(externo.HOT_PREFIX):
            continue
        folder = holding(files, digest, name, identity)
        if folder is None:
            continue
        manifest = json.loads(files[f"copias/{folder}/manifiesto.json"].data)
        fixed = [i["copia_de_dia"] for i in manifest["dias_excluidos"] if i.get("copia_de_dia")]
        if all(
            holding(files, digest, d["copia"], (d["sha256"], d["sha256_manifiesto"])) for d in fixed
        ):
            found.append(name)
    return max(found, default=None)


@dataclass
class Visit:
    """The faults of one visit."""

    fail_get: frozenset[str] = frozenset()  # discos, obs, req, desafio
    downloads: str | None = None  # "fail" or "bad", for the downloads the mask picks
    mask: int = 0
    cut_in_downloads: int | None = None  # the downloads placed before the cut
    cut_at: int | None = None  # the command of the batch before (or inside) which it is cut
    cut_before: str | None = None  # or the file before whose put it is cut
    cut_before_save: bool = False  # after the cache, before the last state
    cut_before_cache: bool = False  # before the cache, and so before the last state
    full: bool = False  # -Completa, or 30 days since the last full check


class Pc:
    """One disk and the protocol of tools/pc/sincronizar.ps1 on it, step by step: what it
    downloads and checks, how it numbers its observation, what it computes from its own
    bytes, what it deletes, what it sends and in which order, and what it keeps."""

    def __init__(self, machine: ExternalDisk, disk: str) -> None:
        self.m = machine
        self.s = machine.s
        self.disk = disk
        self.files: dict[str, File] = {}
        self.estado: dict[str, Any] | None = None  # .kbot-estado.json; None if lost
        self.huellas: dict[str, tuple[tuple[int, int], str]] | None = {}  # None: unreadable
        self.marker = False  # .kbot-disco, written in the first visit
        self.nonces = 0
        self.blocked = False
        self.cache: dict[str, tuple[tuple[int, int], str]] = {}  # during a visit
        self.computed: set[str] = set()
        self.full = False

    # -- reading -------------------------------------------------------------------------
    def _public(self, name: str) -> Any:
        try:
            return json.loads((self.s.base / "publico" / name).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _own(self, name: str, failed: bool) -> Any:
        if failed:
            return None
        try:
            return json.loads((self.s.receipts / name).read_bytes())
        except (OSError, ValueError):
            return None

    def _digest(self, key: str, fresh: bool) -> str:
        """Get-Sha256: the cache by size and time answers, except in a full check and when
        a fresh computation is asked; once computed in a visit, never again."""
        stamp = self.files[key].stamp()
        known = key in self.cache and self.cache[key][0] == stamp
        if known and (key in self.computed or (not fresh and not self.full)):
            return self.cache[key][1]
        digest = sha(self.files[key].data)
        self.cache[key] = (stamp, digest)
        self.computed.add(key)
        return digest

    # -- the visit ---------------------------------------------------------------------
    def visit(self, faults: Visit) -> None:
        m, s, disk = self.m, self.s, self.disk
        own_point, own_request = point_name(disk), request_name(disk)
        new_marker, self.marker = not self.marker, True
        self.cache = dict(self.huellas or {})
        self.computed = set()
        estado = self.estado or {}
        pending_full = bool(estado.get("completa_pendiente"))  # a full check not finished
        self.full = (
            faults.full
            or self.huellas is None
            or self.estado is None
            or not estado.get("completa")
            or pending_full
        )
        if self.full and not pending_full:
            # Recorded before anything else of the visit, cleared only after the cache.
            self.estado = {**estado, "completa_pendiente": True}
        m.starting(self)
        # 1. what the server publishes; the index and the acknowledgements are required
        indice = self._public("generaciones.json")
        procesados = self._public("procesados.json")
        if indice is None or procesados is None:
            return
        discos = None if "discos" in faults.fail_get else self._public("discos.json")
        local = int(estado.get("secuencia") or 0)
        subidos = dict(estado.get("subidos") or {})
        mine = (discos or {}).get(disk) or {}
        observada = int(mine.get("observacion") or 0)
        ultima = self._own(own_point, "obs" in faults.fail_get)
        enviada, remote_ok = 0, False
        if isinstance(ultima, dict) and ultima.get("disco") == disk and "secuencia" in ultima:
            enviada, remote_ok = int(ultima["secuencia"]), True
        pending = estado.get("resincronizar")
        if not pending:
            peticion = self._own(own_request, "req" in faults.fail_get)
            if isinstance(peticion, dict) and peticion.get("disco") == disk:
                pending = peticion.get("nonce")
        resynced = bool(pending) and mine.get("resincronizacion") == pending
        reliable = local > 0 or remote_ok or new_marker or resynced
        if reliable:
            pending = None
        elif not pending:
            self.nonces += 1
            pending = f"{DISKS.index(disk)}{self.nonces:031x}"
        number = max(observada, local, enviada) + 1
        register = dict(m.catalog.register)  # copias/registro.jsonl, required
        listing = sorted(m.catalog.present)  # ls -1 copias
        errors = 0 if reliable else 1
        # 2. what is wrong or missing on the disk
        pendientes = [g for g in indice if self.full or disk not in g["verificada_en_discos"]]
        wanted: list[tuple[str, bytes, str, str | None]] = []
        for g in indice:
            for item in g["archivos"]:
                key = f"archivo/{item['ruta']}"
                wrong = True
                if key in self.files:
                    check = g in pendientes
                    wrong = check and self._digest(key, check) != item["sha256"]
                    if len(self.files[key].data) != item["bytes"]:
                        wrong = True
                if wrong:
                    data = (s.root / item["ruta"]).read_bytes()
                    wanted.append((key, data, item["sha256"], None))

        def add_copy(name: str) -> None:
            dump_sha, manifest_sha = register[name]
            if self._find(name, dump_sha, manifest_sha):
                return
            target, n = name, 1
            while target in folders(self.files):
                target = f"{name}~{dump_sha[:8]}" + (f"-{n}" if n > 1 else "")
                n += 1
            dump, manifest = m.catalog.present[name]
            wanted.append((f"copias/{target}/volcado.age", dump, dump_sha, target))
            wanted.append((f"copias/{target}/manifiesto.json", manifest, manifest_sha, target))

        for name in listing:
            if name.startswith("dia-") and name in register:
                add_copy(name)
        hot = [n for n in listing if n.startswith(externo.HOT_PREFIX) and n in register]
        if hot:
            add_copy(next(n for n in hot if n[9:17] == hot[-1][9:17]))
        # 3. download, check, and only then into place: a copy whole or not at all
        arrived: dict[int, bytes] = {}
        broken: set[str] = set()
        for i, (_key, data, expected, folder) in enumerate(wanted):
            hit = faults.downloads is not None and (faults.mask >> (i % 16)) & 1
            if hit and faults.downloads == "fail":
                errors += 1
                if folder:
                    broken.add(folder)
                continue
            payload = bytes([data[0] ^ 1]) + data[1:] if hit else data
            if sha(payload) != expected:
                errors += 1
                if folder:
                    broken.add(folder)
                continue
            arrived[i] = payload
        placements: list[list[tuple[str, bytes]]] = []
        assembled: dict[str, list[tuple[str, bytes]]] = {}
        for i, (key, _data, _expected, folder) in enumerate(wanted):
            if i not in arrived:
                continue
            if folder is None:
                placements.append([(key, arrived[i])])
            elif folder not in broken:
                assembled.setdefault(folder, []).append((key, arrived[i]))
        placements += list(assembled.values())
        for k, placement in enumerate(placements):
            if faults.cut_in_downloads == k:
                return  # cut: nothing sent, nothing saved; what was placed stays
            for key, payload in placement:
                self.files[key] = File(payload, m.tick())
                self._digest(key, True)
        # 4. the receipts, computed again on the disk
        out: dict[str, bytes] = {}
        entire: set[str] = set()
        for g in pendientes:
            archivos, whole = [], True
            for item in g["archivos"]:
                key = f"archivo/{item['ruta']}"
                if key not in self.files:
                    whole = False
                    continue
                digest, size = self._digest(key, True), len(self.files[key].data)
                if digest != item["sha256"] or size != item["bytes"]:
                    whole = False
                archivos.append(
                    {"ruta": item["ruta"], "bytes": size, "filas": item["filas"], "sha256": digest}
                )
            if not archivos:
                continue
            receipt = {
                "tipo": "generacion",
                "generacion": g["generacion"],
                "dia": g["dia"],
                "disco": disk,
                "archivos": archivos,
            }
            out[f"recibo_{g['generacion']}.json"] = dumps(receipt)
            if whole:
                entire.add(g["generacion"])
            else:
                errors += 1
        # 5. the challenges of this disk, answered from the disk only
        if "desafio" not in faults.fail_get:
            for path in sorted((s.base / "publico").glob("desafio_*.json")):
                challenge = json.loads(path.read_text("utf-8"))
                if challenge["disco"] != disk or challenge["generacion"] not in entire:
                    continue
                hashes = []
                for p in challenge["pruebas"]:
                    offset, length = p["desde"], p["bytes"]
                    data = self.files[f"archivo/{p['ruta']}"].data[offset : offset + length]
                    hashes.append(sha(bytes.fromhex(p["nonce"]) + data))
                answer = {
                    "tipo": "respuesta",
                    "desafio": challenge["id"],
                    "generacion": challenge["generacion"],
                    "disco": disk,
                    "sha256": hashes,
                }
                out[f"respuesta_{challenge['id']}.json"] = dumps(answer)
        # 6. the recoverable point: the newest hot copy whose exact dependencies are here
        observation = self._observation(number, register, errors == 0)
        chosen = observation["copia"]
        close = True  # the closing goes with every observation
        if reliable:
            out[own_point] = dumps(observation)
            if close:
                out[own_request] = dumps({"tipo": "resincronizar", "disco": disk, "nonce": None})
        else:
            out[own_request] = dumps({"tipo": "resincronizar", "disco": disk, "nonce": pending})
        # 7. delete what the server processed exactly as sent, then upload
        hashes_out = {name: sha(data) for name, data in out.items()}
        batch: list[tuple[str, str]] = [("rm*", "")]
        for name, digest in sorted(procesados.items()):
            if subidos.get(name) == digest and name not in out and name != own_point:
                batch.append(("rm", name))
        for name in sorted(out, key=lambda n: (not n.startswith("resincronizar_"), n)):
            batch += [("put", name), ("rename", name)]
        subidos.update(hashes_out)
        completa = bool(estado.get("completa"))

        def save_state(done: bool, sent: Mapping[str, str]) -> None:
            """Save-State, before sending and after it."""
            self.estado = {
                "secuencia": number if reliable else None,  # kept only when reliable
                "resincronizar": pending,
                "subidos": dict(sent),
                "completa": completa or (done and self.full),
                "completa_pendiente": self.full and not done,
            }

        # The number and what is still to be deleted are kept before sending.
        save_state(False, subidos)
        self.blocked = not reliable
        if not reliable:
            note("a blocked visit asks for a resynchronization")
        if chosen and any(f.startswith(chosen + "~") for f in folders(self.files)):
            note("a disk holding two identities of a copy")
        receipts = s.receipts
        for index, (command, name) in enumerate(batch):
            if faults.cut_at == index and command != "put":
                return  # the connection is cut before this command
            if command == "rm*":
                for leftover in receipts.glob(".subiendo-*"):
                    leftover.unlink()
            elif command == "rm":
                (receipts / name).unlink(missing_ok=True)
            elif command == "put":
                if faults.cut_before == name:
                    return  # the connection is cut before this put
                temporary = receipts / f".subiendo-{name}"
                temporary.write_bytes(b"")  # emptied first, as OpenSSH does
                if faults.cut_at == index:
                    return
                temporary.write_bytes(out[name])
            else:
                data = (receipts / f".subiendo-{name}").read_bytes()
                m.sending(self, name, data, number)
                os.replace(receipts / f".subiendo-{name}", receipts / name)
                if name == own_point:
                    m.sent.setdefault(disk, {}).setdefault(number, {})[sha(data)] = json.loads(data)
                elif name.startswith("recibo_"):
                    m.put_after.setdefault(disk, set()).add(externo._identity(receipts / name))
        present = {p.name for p in receipts.iterdir() if not p.name.startswith(".")}
        if faults.cut_before_cache:
            return  # neither the cache nor the last state saved
        self.huellas = self._cache_to_save()
        m.fingerprints_saved(self)
        if faults.cut_before_save:
            return  # the cache saved, the last state not
        save_state(True, {n: h for n, h in subidos.items() if n in present})

    def _cache_to_save(self) -> dict[str, tuple[tuple[int, int], str]]:
        """A full check keeps in the cache only what it computed (E4C3-32)."""
        return {k: v for k, v in self.cache.items() if not self.full or k in self.computed}

    def _find(self, name: str, dump_sha: str, manifest_sha: str) -> str | None:
        """Find-Copy: a folder of that copy with exactly that identity, by the cache."""
        for folder in sorted(folders(self.files)):
            if folder != name and not folder.startswith(name + "~"):
                continue
            dump, manifest = f"copias/{folder}/volcado.age", f"copias/{folder}/manifiesto.json"
            if (
                dump in self.files
                and manifest in self.files
                and self._digest(dump, False) == dump_sha
                and self._digest(manifest, False) == manifest_sha
            ):
                return folder
        return None

    def _observation(
        self, number: int, register: Mapping[str, tuple[str, str]], clean: bool
    ) -> dict[str, Any]:
        """Step 6 of the script: the folders of hot copies, newest first, and the first one
        whose files are those of the register and whose fixed day copies are all here."""
        candidates = sorted(
            (f for f in folders(self.files) if f.startswith(externo.HOT_PREFIX)), reverse=True
        )
        for folder in candidates:
            name = folder.split("~")[0]
            if name not in register:
                continue
            dump, manifest = f"copias/{folder}/volcado.age", f"copias/{folder}/manifiesto.json"
            if dump not in self.files or manifest not in self.files:
                continue
            if (self._digest(dump, False), self._digest(manifest, False)) != register[name]:
                continue
            content = json.loads(self.files[manifest].data)
            held, missing = [], False
            for item in content["dias_excluidos"]:
                dep = item.get("copia_de_dia")
                if dep is None:
                    continue
                if not self._find(dep["copia"], dep["sha256"], dep["sha256_manifiesto"]):
                    missing = True
                    break
                held.append({k: dep[k] for k in ("copia", "sha256", "sha256_manifiesto")})
            if missing:
                continue
            return {
                "tipo": "punto",
                "disco": self.disk,
                "secuencia": number,
                "copia": name,
                "sha256": register[name][0],
                "sha256_manifiesto": register[name][1],
                "manifiesto_base64": base64.b64encode(self.files[manifest].data).decode(),
                "dependencias": held,
                "sin_errores": clean,
            }
        return {
            "tipo": "punto",
            "disco": self.disk,
            "secuencia": number,
            "copia": None,
            "sin_errores": clean,
        }


class Watched(externo.Verifier):
    """The real verifier, with the model told of each confirmation, save, announcement,
    publication and read at the moment it happens."""

    def __init__(self, model: ExternalDisk, ops: durable.FileOps) -> None:
        s = model.s
        super().__init__(
            lambda: s.conn,  # type: ignore[arg-type,return-value]
            base=s.base,
            archive_root=s.root,
            receipts=s.receipts,
            copies=s.copies,
            owner=None,
            clock=lambda: s.now,
            ops=ops,
            nonce=model.nonce_bytes,
        )
        self.model = model
        self.read: list[str] = []  # every attempt, in order, also those that fail
        self.reading = False
        self.saved = False
        self.uncertain = False  # the save in place, its directory not fsynced
        self.current: str | None = None  # the file being read
        self.seen: str | None = None  # the identity of the receipt being processed
        self.admitted_at: str | None = None  # the file whose reading first admitted a disk

    def _confirm(self) -> None:
        super()._confirm()
        self.model.confirmed(self.state, saved=False)

    def _save(self) -> None:
        try:
            super()._save()
        except durable.PersistenceError:
            step = getattr(self.ops, "step", None)
            self.uncertain = step == "fsync_directory"
            self.model.save_failed(self.state, step)
            raise
        self.saved = True
        self.model.confirmed(self.state, saved=True)

    def _announce(self) -> None:
        self.model.announcing(self.state)
        super()._announce()
        self.model.announced()

    def _publish(self, name: str, value: Any) -> None:
        self.model.publishing(name, value)
        super()._publish(name, value)
        if name == "generaciones.json":
            self.reading = True

    def _one(self, conn: Any, name: str, *args: Any) -> None:
        self.read.append(name)
        self.current = name
        super()._one(conn, name, *args)

    def _receipt(self, conn: Any, document: Any, digest: str, *args: Any) -> None:
        self.seen = args[-1]  # its stamp, as read
        super()._receipt(conn, document, digest, *args)

    def _admit(self, disk: str) -> dict[str, Any]:
        new = disk not in self.state["discos"]
        record = super()._admit(disk)
        if new:
            self.admitted_at = self.admitted_at or self.current
            self.model.admitting(disk, self.seen)
        return record


def guarded(function: Callable[..., None]) -> Callable[..., None]:
    """A step that ends leaves the machine sound; one that fails does not, and then the end
    of the sequence checks nothing more (its first failure is the one reported)."""

    @functools.wraps(function)
    def step(self: ExternalDisk, *args: Any, **kwargs: Any) -> None:
        self.sound = False
        function(self, *args, **kwargs)
        self.sound = True

    return step


class ExternalDisk(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.folder = Path(tempfile.mkdtemp(prefix="kbot-modelo-"))
        self.s = Setup(self.folder)
        self.catalog = Catalog(self.s)
        self.pcs = {disk: Pc(self, disk) for disk in DISKS}
        self.in_use: list[str] = list(DISKS[:2])
        self.enabled: frozenset[str] = frozenset()
        self.eio: set[str] = set()
        self.unpublished: set[str] = set()
        self.fail_get: set[str] = set()
        self.downloads: str | None = None
        self.clock = 0
        self.ids = 0
        # What the rules follow.
        self.durable: dict[str, Any] | None = externo.empty()  # the state known on disk
        self.legit: dict[str, set[str]] = {}  # public file -> every content published legitimately
        self.max_counter: dict[str, int] = {}
        self.accepted: dict[str, int] = {}  # the highest counter of any state in place
        self.sent: dict[str, dict[int, dict[str, dict[str, Any]]]] = {}  # number -> SHA -> doc
        self.entire_receipts: set[str] = set()  # SHA-256 of receipts of an entire disk
        self.fences: dict[str, set[str]] = {}  # retired disk -> identities at its retirement
        # A retirement in place but not known durable (its last fsync failed): its fence
        # applies as soon as a confirmed state shows the disk retired.
        self.pending_fences: dict[str, set[str]] = {}
        self.full_open: dict[str, bool] = {}  # a full check begun, its fingerprints not saved
        self.put_after: dict[str, set[str]] = {}  # disk -> receipts its PC put since then
        self.answers: list[tuple[dict[str, Any], dict[str, Any]]] = []  # (before, after) saves
        self.sound = True
        self.started = False
        self.patches = [
            mock.patch.object(externo, "PER_RUN", READS),
            mock.patch.object(
                externo, "uuid", types.SimpleNamespace(UUID=uuid.UUID, uuid4=self._uuid)
            ),
            mock.patch.object(externo, "secrets", types.SimpleNamespace(randbelow=self._below)),
        ]
        for patch in self.patches:
            patch.start()

    # Deterministic challenges, so that every run of a sequence is the same.
    def _uuid(self) -> uuid.UUID:
        self.ids += 1
        return uuid.UUID(int=self.ids)

    def _below(self, n: int) -> int:
        self.ids += 1
        return (self.ids * 7919) % n

    def nonce_bytes(self, n: int) -> bytes:
        self.ids += 1
        return hashlib.sha256(str(self.ids).encode()).digest()[:n]

    def tick(self) -> int:
        self.clock += 1
        return self.clock

    def teardown(self) -> None:
        try:
            if self.started and self.sound:
                self.recover()
        finally:
            for patch in reversed(self.patches):
                patch.stop()
            shutil.rmtree(self.folder, ignore_errors=True)

    @initialize(enabled=st.frozensets(st.sampled_from(KINDS), min_size=1, max_size=6))
    @guarded
    def choose_the_faults(self, enabled: frozenset[str]) -> None:
        self.enabled = enabled
        self.started = True

    @initialize(
        phase=st.sampled_from(
            ["cold", "published", "admitted", "verified", "observation pending", "resync pending"]
        )
    )
    @guarded
    def a_healthy_start(self, phase: str) -> None:
        """Where the faults begin: from nothing, or from a healthy phase of the protocol, so
        that the search does not spend itself on the start (fourteenth review)."""
        if phase == "cold":
            return
        self.run()
        if phase == "published":
            return
        for _ in range(1 if phase == "admitted" else 2):
            for disk in self.in_use:
                self.visit(disk)
                self.run()
        if phase == "observation pending":
            self.visit(self.in_use[0])
        elif phase == "resync pending":
            self.blind_visit(self.in_use[0], frozenset({"obs", "discos"}))

    # -- R1, R2, R6, R7: at each confirmation, save and publication ------------------------
    def confirmed(self, state: dict[str, Any], *, saved: bool) -> None:
        new = copy.deepcopy(state)
        for disk in list(self.pending_fences):
            fence = self.pending_fences.pop(disk)
            if disk not in new["discos"] and disk in new.get("retirados", {}):
                self.fences[disk] = fence
        for disk, record in new["discos"].items():
            counter = int(record.get("observacion", 0))
            assert counter >= self.max_counter.get(disk, 0), "R2: the counter went back"
            self.max_counter[disk] = counter
            digest = record.get("sha256_observacion")
            if digest is None:
                assert record.get("punto") is None, "R2: a point without its observation"
                continue
            documents = self.sent.get(disk, {}).get(counter, {})
            assert digest in documents, (
                "R2: not an observation the PC put in place with that number"
            )
            name = documents[digest]["copia"]
            expected = (
                None
                if name is None
                else {"copia": name, "hora": externo.copy_time(name).isoformat()}
            )
            assert record.get("punto") == expected, "R2: not the point of that observation"
            before = ((self.durable or {}).get("discos", {}).get(disk) or {}).get("punto")
            if saved and before and expected != before:
                note(
                    "a point replaced, also by an older one or none"
                    if not expected or expected["copia"] < before["copia"]
                    else "a point replaced by a newer one"
                )
        for disk in [d for d in self.fences if d in new["discos"]]:
            del self.fences[disk]  # admitted again for good; R7 checked it as it happened
        for pair in new["pares"].values():
            if pair.get("valido"):
                assert pair["recibo"] in self.entire_receipts, (
                    "R6: a pair valid without an entire disk"
                )
        if saved:
            self.answers.append((copy.deepcopy(self.durable or externo.empty()), new))
        self.durable = new
        self._in_place(new)

    def save_failed(self, state: dict[str, Any], step: str | None) -> None:
        if step == "fsync_directory":  # in place, but maybe not on the disk
            self.durable = None
            self._in_place(state)

    def _in_place(self, state: Mapping[str, Any]) -> None:
        for disk, record in state["discos"].items():
            self.accepted[disk] = max(self.accepted.get(disk, 0), int(record.get("observacion", 0)))

    def announcing(self, state: Mapping[str, Any]) -> None:
        assert self.durable is not None, "R1: announced from a state not known durable"
        assert canonical(state) == canonical(self.durable), "R1: announced a state not durable"

    def announced(self) -> None:
        assert self.durable is not None
        published = {
            p.name[len("desafio_") : -len(".json")]
            for p in (self.s.base / "publico").glob("desafio_*.json")
        }
        assert published == set(self._challenges(self.durable)), (
            "R1: the challenges are not the pending ones"
        )

    @staticmethod
    def _challenges(state: Mapping[str, Any]) -> dict[str, Any]:
        return {
            p["desafio"]["id"]: p["desafio"]["publico"]
            for p in state["pares"].values()
            if p.get("desafio")
        }

    def projection(self, name: str) -> Any:
        """What the durable state says each public file holds; the warnings, what the base
        says of the retired days (E4C4-34)."""
        if name == "avisos.json":
            return {
                "retirados_sin_copia_vigente": [
                    {"dia": day.isoformat(), "generacion": generation}
                    for day, generation in externo.retired_without_copy(self.s.conn)  # type: ignore[arg-type]
                ]
            }
        state = self.durable
        assert state is not None, f"R1: {name} published from a state not known durable"
        if name == "discos.json":
            return {
                disk: {
                    "observacion": int(r.get("observacion", 0)),
                    "sha256": r.get("sha256_observacion"),
                    "resincronizacion": r.get("resincronizacion"),
                }
                for disk, r in state["discos"].items()
            }
        if name == "procesados.json":
            return {n: e.get("sha256") for n, e in state["procesados"].items()}
        if name == "generaciones.json":
            verified: dict[str, list[str]] = {}
            for key, pair in state["pares"].items():
                if pair.get("verificado") and pair.get("valido"):
                    generation, disk = key.split("|")
                    verified.setdefault(generation, []).append(disk)
            return externo.index(externo.server_generations(self.s.conn), verified)  # type: ignore[arg-type]
        identifier = name[len("desafio_") : -len(".json")]
        challenges = self._challenges(state)
        assert identifier in challenges, "R1: a challenge that is not pending"
        return challenges[identifier]

    def publishing(self, name: str, value: Any) -> None:
        assert canonical(value) == canonical(self.projection(name)), (
            f"R1: {name} is not the durable state"
        )
        self.legit.setdefault(name, set()).add(canonical(value))

    @invariant()
    @guarded
    def public_files_come_only_from_publications(self) -> None:
        for path in (self.s.base / "publico").iterdir():
            if path.name.startswith("."):
                continue
            content = canonical(json.loads(path.read_text("utf-8")))
            assert content in self.legit.get(path.name, set()), f"R1: {path.name} written otherwise"

    # -- R4 and R6 at each file the PC puts in place; R7 at each admission -------------------
    def sending(self, pc: Pc, name: str, data: bytes, number: int) -> None:
        """Just before a file of the PC goes in place: its bytes against a witness built
        here, apart from the PC's own code, from the bytes of its disk, the challenge, the
        register and the server's catalog. Size and time stand for the bytes between full
        checks, as the cache of the script does."""
        disk = pc.disk
        document = json.loads(data)
        if name == request_name(disk):
            return
        if name == point_name(disk):
            assert number > self.accepted.get(disk, 0), "R4: a number the server already accepted"
            try:
                request = json.loads((self.s.receipts / request_name(disk)).read_bytes())
            except (OSError, ValueError):
                request = None
            assert not (isinstance(request, dict) and request.get("nonce")), (
                "R4: an observation while a request of its disk stands open"
            )
            sent = {k: v for k, v in document.items() if k != "sin_errores"}
            assert sent in self._witness_points(pc, number), (
                "R6: the observation is not what the disk can restore"
            )
            if pc.full:
                # What a full check has announced is known from then on: no content a copy
                # had before it may be taken for its present one any more.
                for key, f in list(pc.files.items()):
                    if key.startswith("copias/") and len(f.under_stamp) > 1:
                        pc.files[key] = File(f.data, f.version)
            return
        catalog = externo.server_generations(self.s.conn)  # type: ignore[arg-type]
        if name.startswith("respuesta_"):
            path = (
                self.s.base / "publico" / f"desafio_{name[len('respuesta_') : -len('.json')]}.json"
            )
            challenge = json.loads(path.read_text("utf-8"))
            generation = challenge["generacion"]
            assert challenge["disco"] == disk, "R6: an answer to another disk's challenge"
            assert self._entire(pc, generation), "R6: an answer from a disk not entire"
            expected = {
                "tipo": "respuesta",
                "desafio": challenge["id"],
                "generacion": generation,
                "disco": disk,
                "sha256": [
                    sha(
                        bytes.fromhex(item["nonce"])
                        + pc.files[f"archivo/{item['ruta']}"].data[item["desde"] :][: item["bytes"]]
                    )
                    for item in challenge["pruebas"]
                ],
            }
            assert document == expected, "R6: an answer that is not of the disk's bytes"
            return
        generation = document["generacion"]
        assert name == f"recibo_{generation}.json", "R6: a receipt under another name"
        day, files = catalog[generation]
        held = [
            (path, f"archivo/{path}") for path in sorted(files) if f"archivo/{path}" in pc.files
        ]
        expected = {
            "tipo": "generacion",
            "generacion": generation,
            "dia": day.isoformat(),
            "disco": disk,
            "archivos": [
                {
                    "ruta": path,
                    "bytes": len(pc.files[key].data),
                    "filas": files[path].rows,
                    "sha256": sha(pc.files[key].data),
                }
                for path, key in held
            ],
        }
        assert document == expected, "R6: a receipt that is not of the disk's bytes"
        if self._entire(pc, generation):
            self.entire_receipts.add(sha(data))

    def starting(self, pc: Pc) -> None:
        """R6, at the start of every visit: a full check begun and not ended with its
        fingerprints saved is repeated, so the first visit after it never trusts the cache
        that check was about to replace (E4C3-32)."""
        if self.full_open.get(pc.disk):
            note("a full check repeated because it did not save its fingerprints")
            assert pc.full, "R6: a full check left unfinished, and the next visit trusts the cache"
        if pc.full:
            self.full_open[pc.disk] = True

    def fingerprints_saved(self, pc: Pc) -> None:
        if pc.full:
            self.full_open[pc.disk] = False

    def _entire(self, pc: Pc, generation: str) -> bool:
        files = self.s.conn.generations[generation][1]
        return all(
            pc.files.get(f"archivo/{path}", File(b"", 0)).data == data
            for path, data in files.items()
        )

    def _witness_points(self, pc: Pc, number: int) -> list[dict[str, Any]]:
        """The observations the disk's bytes allow: the newest hot copy it can restore, with
        the identity of the register, its manifest as it is on the disk and exactly the day
        copies that manifest fixes. In a full check, from the bytes as they are. Between
        full checks a file whose size and time have not changed may still be taken for any
        content it had under them (the cache of the script, by size and time), so each such
        choice gives one allowed observation; the record of those contents is the model's
        own, never the PC's cache."""
        register = self.catalog.register
        keys = [
            k
            for k, f in pc.files.items()
            if k.startswith("copias/") and len(f.under_stamp) > 1 and not pc.full
        ]
        choices = [pc.files[k].under_stamp for k in keys]
        allowed = []
        for combination in itertools.product(*choices):
            chosen = dict(zip(keys, combination, strict=True))

            def digest(key: str, chosen: dict[str, str] = chosen) -> str:
                return chosen.get(key) or sha(pc.files[key].data)

            name = restorable(pc.files, digest, register)
            witness: dict[str, Any] = {
                "tipo": "punto",
                "disco": pc.disk,
                "secuencia": number,
                "copia": name,
            }
            if name is not None:
                folder = holding(pc.files, digest, name, register[name])
                manifest = pc.files[f"copias/{folder}/manifiesto.json"].data
                fixed = [
                    item["copia_de_dia"]
                    for item in json.loads(manifest)["dias_excluidos"]
                    if item.get("copia_de_dia")
                ]
                witness |= {
                    "sha256": register[name][0],
                    "sha256_manifiesto": register[name][1],
                    "manifiesto_base64": base64.b64encode(manifest).decode(),
                    "dependencias": [
                        {
                            "copia": d["copia"],
                            "sha256": d["sha256"],
                            "sha256_manifiesto": d["sha256_manifiesto"],
                        }
                        for d in fixed
                    ],
                }
            allowed.append(witness)
        return allowed

    def admitting(self, disk: str, seen: str | None) -> None:
        """R7, at the very admission: a retired disk comes back only by a receipt that was
        not in recibos/ when it was retired and that its PC put in place afterwards."""
        fence = self.fences.get(disk)
        if fence is None:
            return
        note("a retired disk admitted again")
        assert seen not in fence, "R7: admitted again by a receipt there at its retirement"
        assert seen in self.put_after.get(disk, set()), (
            "R7: admitted again by a receipt its PC did not put after the retirement"
        )

    # -- the server ---------------------------------------------------------------------
    def _loaded(self) -> dict[str, Any]:
        try:
            state = durable.read_json(self.s.base / "privado" / "estado.json")
        except (OSError, ValueError):
            return externo.empty()
        return state if isinstance(state, dict) else externo.empty()

    def _expected_reads(
        self,
        start: Mapping[str, Any],
        names: list[str],
        eio: frozenset[str],
        admitted_at: str | None,
        final: Mapping[str, Any],
    ) -> list[str]:
        """R5: every attempt a run must make, in order. First, in name order, the files that
        are new or changed since processed and not known unreadable, up to READS; once a
        disk is admitted, also what was refused only for the lack of room. Then, with the
        reads left over, the known unreadable files, the longest waiting first, with the
        ones that failed in this very run at the end."""
        unreadable_then = start.get("ilegibles", {})
        processed = start["procesados"]
        current = int(start.get("ejecucion", 0)) + 1
        first: list[str] = []
        opened = False  # the records refused for the lack of room are gone
        for name in names:
            if len(first) == READS:
                break
            if name in unreadable_then:
                continue
            entry = processed.get(name) or {}
            seal = entry.get("sello")
            unchanged = (
                bool(seal) and name not in eio and externo._identity(self.s.receipts / name) == seal
            )
            if unchanged and not (opened and entry.get("por_discos")):
                continue
            first.append(name)
            if name == admitted_at:
                opened = True
        waiting = {n: r for n, r in unreadable_then.items() if n in names}
        waiting |= {n: current for n in first if final.get("ilegibles", {}).get(n) == current}
        retried = sorted(waiting, key=lambda n: (waiting[n], n))
        return first + retried[: READS - len(first)]

    def run(self, step: tuple[str, int] | None = None) -> None:
        state = self._loaded()
        names = sorted(n for n in os.listdir(self.s.receipts) if not n.startswith("."))
        eio = frozenset(self.eio)
        v = Watched(self, Faulty(step) if step else Fast())
        self.answers = []
        with (
            contextlib.suppress(durable.PersistenceError),
            unreadable(eio),
            unpublishable(frozenset(self.unpublished)),
        ):
            v.run()
        if v.reading:
            expected = self._expected_reads(state, names, eio, v.admitted_at, v.state)
            assert v.read == expected, f"R5: read {v.read}, the queue gives {expected}"
            if any(n in state.get("ilegibles", {}) for n in v.read):
                note("an unreadable file retried with the reads left over")
        for before, after in self.answers:
            for disk, record in after["discos"].items():
                nonce = record.get("resincronizacion")
                if not nonce or nonce == (before["discos"].get(disk) or {}).get("resincronizacion"):
                    continue
                observation = point_name(disk)
                identity = externo._identity(self.s.receipts / observation)
                settled = identity is None or (
                    observation not in after.get("ilegibles", {})
                    and (after["procesados"].get(observation) or {}).get("sello") == identity
                )
                assert settled, "R8: a resynchronization answered before its observation settled"
                note("a resynchronization answered")

    def retire(self, disk: str, step: tuple[str, int] | None = None) -> bool:
        # The fence of R7, taken here apart from the verifier's own barrier.
        fence = {
            identity
            for path in self.s.receipts.iterdir()
            if not path.name.startswith(".") and (identity := externo._identity(path))
        }
        v = Watched(self, Faulty(step) if step else Fast())
        with (
            contextlib.suppress(durable.PersistenceError, OSError),
            unreadable(frozenset(self.eio)),
            unpublishable(frozenset(self.unpublished)),
        ):
            v.retire_disk(disk)
        if v.saved:
            self.fences[disk] = fence
            self.put_after[disk] = set()
            if disk in self.in_use:
                self.in_use.remove(disk)
        elif v.uncertain:  # in place, not known durable: the owner will try again
            self.pending_fences[disk] = fence
            self.put_after[disk] = set()
        return v.saved

    def bring(self, disk: str) -> None:
        if disk not in self.in_use:
            self.in_use.append(disk)

    # -- the actions -------------------------------------------------------------------
    def visit(self, disk: str, faults: Visit | None = None) -> None:
        faults = faults or Visit()
        self.pcs[disk].visit(
            replace(
                faults,
                fail_get=frozenset(self.fail_get) | faults.fail_get,
                downloads=faults.downloads or self.downloads,
                mask=faults.mask if faults.downloads or not self.downloads else 0xFFFF,
            )
        )

    def lasting(self, group: str, what: str | None) -> None:
        if group == "downloads":
            self.downloads = None if self.downloads == what else what
        else:
            getattr(self, group).symmetric_difference_update({what})

    def lose_state(self, disk: str) -> None:
        self.pcs[disk].estado = None

    def blind_visit(self, disk: str, failed: frozenset[str]) -> None:
        self.pcs[disk].estado = None
        self.visit(disk, Visit(fail_get=failed))

    def junk_arrives(self, count: int, unreadable_too: bool) -> None:
        for name in [n for n in JUNK if not (self.s.receipts / n).exists()][:count]:
            (self.s.receipts / name).write_bytes(b"not a receipt")
            if unreadable_too:
                self.eio.add(name)

    def stuck_observation_then_resync(self, disk: str) -> None:
        """E4C3-21: the disk's last observation cannot be read on the server while its PC,
        having lost its state and its references, asks for a resynchronization."""
        self.visit(disk)
        self.eio.add(point_name(disk))
        self.run()
        self.blind_visit(disk, frozenset({"obs", "discos"}))
        self.run()

    def counter_ahead(self, disk: str, reserved: bool = True) -> None:
        """E4C3-16, its number: the server's counter far ahead of what the PC can see, and
        the PC loses its state. Two ways. Numbers reserved by visits cut before their
        observation, then one observation accepted while discos.json cannot be published:
        the gap is in the numbers, from a single acceptance. Or discos.json and the disk's
        own observation that cannot be downloaded."""
        if reserved:
            for _ in range(3):
                self.visit(disk, Visit(cut_before=point_name(disk)))
            self.unpublished.add("discos.json")
            self.visit(disk)
            self.run()
            self.lose_state(disk)
            self.fail_get.add("obs")
        else:
            for _ in range(2):
                self.visit(disk)
                self.run()
            self.lose_state(disk)
            self.fail_get |= {"discos", "obs"}

    def request_left_open(self, disk: str) -> None:
        """E4C3-16, its closing: a request stays open in recibos/ and cannot be downloaded,
        while the number becomes reliable by another way."""
        self.blind_visit(disk, frozenset({"obs", "discos"}))
        self.fail_get.add("req")

    def the_disk_loses_its_point(self, disk: str, every_copy: bool) -> None:
        """E4C3-10: the disk loses its newest hot copy, or all of them, and cannot download
        them again: its next observation goes back to an older copy, or to none."""
        pc = self.pcs[disk]
        hot = sorted({f for f in folders(pc.files) if f.startswith(externo.HOT_PREFIX)})
        for folder in hot if every_copy else hot[-1:]:
            for key in [k for k in pc.files if k.startswith(f"copias/{folder}/")]:
                del pc.files[key]
        self.downloads = "fail"

    def older_copy_damaged_behind(self, disk: str) -> None:
        """E4C3-32, its second half: an older hot copy changes keeping size and time behind
        a newer one, which a full check finds restorable first and so does not look at the
        older; then the newer one is lost and cannot be fetched again. The next visit must
        not take the older one for whole on a fingerprint from before that full check."""
        pc = self.pcs[disk]

        def hot() -> list[str]:
            return sorted(f for f in folders(pc.files) if f.startswith(externo.HOT_PREFIX))

        if len(hot()) < 2:
            if self.catalog.day < 6:
                self.catalog.new_day()
            self.visit(disk)
        if len(hot()) < 2:
            return
        dump = f"copias/{hot()[0]}/volcado.age"
        if dump in pc.files:
            old = pc.files[dump]
            damaged = bytes([old.data[0] ^ 0xFF]) + old.data[1:]
            pc.files[dump] = File(damaged, old.version, (*old.under_stamp, sha(damaged)))
        self.visit(disk, Visit(full=True))
        self.the_disk_loses_its_point(disk, every_copy=False)

    # -- the rules -----------------------------------------------------------------------
    @rule(data=st.data(), times=st.integers(min_value=1, max_value=4))
    @guarded
    def server_runs(self, data: st.DataObject, times: int) -> None:
        """Several runs in a row, as the timer runs every 15 minutes and the PC visits once
        a week: the faults that need runs without a visit in between come up."""
        for _ in range(times):
            step = data.draw(st.sampled_from(STEPS)) if "persist" in self.enabled else None
            self.run(step)

    @rule(data=st.data())
    @guarded
    def pc_visits(self, data: st.DataObject) -> None:
        disk = data.draw(st.sampled_from(self.in_use))
        faults = Visit(full=data.draw(st.booleans()))
        if "cut" in self.enabled:
            faults.cut_at = data.draw(st.one_of(st.none(), st.integers(0, 14)))
            faults.cut_before_save = data.draw(st.booleans())
            faults.cut_before_cache = data.draw(st.booleans())
            faults.cut_in_downloads = data.draw(st.one_of(st.none(), st.integers(0, 3)))
        if "downloads" in self.enabled and self.downloads:
            faults.downloads = self.downloads
            faults.mask = data.draw(st.integers(0, 0xFFFF))
        self.visit(disk, faults)

    @precondition(lambda self: bool(set(LASTING) & self.enabled))
    @rule(data=st.data())
    @guarded
    def a_lasting_fault_starts_or_stops(self, data: st.DataObject) -> None:
        group = data.draw(st.sampled_from(sorted(set(LASTING) & self.enabled)))
        choices = {
            "eio": [point_name(d) for d in DISKS]
            + [request_name(d) for d in DISKS]
            + [RECEIPT, f"recibo_{SECOND}.json"],
            "unpublished": list(PUBLIC),
            "fail_get": ["obs", "req", "discos", "desafio"],
            "downloads": ["fail", "bad"],
        }[group]
        self.lasting(group, data.draw(st.sampled_from(choices)))

    @rule()
    @guarded
    def every_fault_stops(self) -> None:
        self.eio.clear()
        self.unpublished.clear()
        self.fail_get.clear()
        self.downloads = None

    @precondition(lambda self: "state_loss" in self.enabled)
    @rule(data=st.data())
    @guarded
    def pc_loses_its_state(self, data: st.DataObject) -> None:
        self.lose_state(data.draw(st.sampled_from(self.in_use)))

    @precondition(lambda self: "cache_loss" in self.enabled)
    @rule(data=st.data())
    @guarded
    def pc_loses_its_cache(self, data: st.DataObject) -> None:
        self.pcs[data.draw(st.sampled_from(self.in_use))].huellas = None

    @precondition(lambda self: "state_loss" in self.enabled)
    @rule(
        data=st.data(), failed=st.frozensets(st.sampled_from(["obs", "req", "discos"]), min_size=1)
    )
    @guarded
    def pc_visits_blind(self, data: st.DataObject, failed: frozenset[str]) -> None:
        """A PC that lost its state and cannot download some of its references: the path to
        a request of resynchronization, and to the deepest faults."""
        self.blind_visit(data.draw(st.sampled_from(self.in_use)), failed)

    @precondition(lambda self: self.catalog.day < 6)
    @rule()
    @guarded
    def the_server_makes_new_copies(self) -> None:
        self.catalog.new_day()

    @precondition(lambda self: "remade" in self.enabled)
    @rule()
    @guarded
    def a_day_copy_is_made_again(self) -> None:
        if self.catalog.remake_a_day_copy():
            note("a day copy made again with another identity")

    @precondition(lambda self: SECOND not in self.s.conn.generations)
    @rule()
    @guarded
    def the_server_archives_another_generation(self) -> None:
        self.s.add_generation(SECOND, date(2026, 11, 23))

    @precondition(lambda self: "disk_damage" in self.enabled)
    @rule(data=st.data(), how=st.sampled_from(["changed", "changed unseen", "truncated", "lost"]))
    @guarded
    def the_disk_is_damaged(self, data: st.DataObject, how: str) -> None:
        """A file of the archive or of a copy changes, is cut short or is lost (a copy is
        lost whole). A changed byte that keeps size and time is seen only by a full check;
        a manifest is read as JSON, so its damage is always seen."""
        pc = self.pcs[data.draw(st.sampled_from(self.in_use))]
        if not pc.files:
            return
        key = data.draw(st.sampled_from(sorted(pc.files)))
        old = pc.files[key]
        if how == "lost":
            folder = "/".join(key.split("/")[:2]) + "/" if key.startswith("copias/") else key
            for k in [k for k in pc.files if k == key or k.startswith(folder)]:
                del pc.files[k]
        elif how == "truncated":
            pc.files[key] = File(old.data[: len(old.data) // 2], self.tick())
        else:
            unseen = how == "changed unseen" and not key.endswith("manifiesto.json")
            damaged = bytes([old.data[0] ^ 0xFF]) + old.data[1:]
            if unseen:
                pc.files[key] = File(damaged, old.version, (*old.under_stamp, sha(damaged)))
            else:
                pc.files[key] = File(damaged, self.tick())

    @precondition(lambda self: "disk_damage" in self.enabled)
    @rule(data=st.data())
    @guarded
    def a_file_with_a_fingerprint_kept_rots(self, data: st.DataObject) -> None:
        """Silent corruption, the reason for the full check: a byte changes, keeping size and
        time, in a file whose fingerprint the PC keeps. Drawn on its own: the changed byte of
        the rule above rarely falls on such a file. Only a full check may see it, and the
        recovery at the end of every sequence begins with one (E4C3-11)."""
        pc = self.pcs[data.draw(st.sampled_from(self.in_use))]
        kept = sorted(
            key
            for key, (stamp, _digest) in (pc.huellas or {}).items()
            if key in pc.files
            and pc.files[key].stamp() == stamp
            and not key.endswith("manifiesto.json")
        )
        if kept:
            _damage_unseen(pc, data.draw(st.sampled_from(kept)))
            note("a file with a fingerprint kept changes, keeping size and time")

    @precondition(lambda self: "obs_damaged" in self.enabled)
    @rule(data=st.data(), empty=st.booleans())
    @guarded
    def a_file_of_the_disk_is_damaged_on_the_server(self, data: st.DataObject, empty: bool) -> None:
        disk = data.draw(st.sampled_from(DISKS))
        path = self.s.receipts / data.draw(st.sampled_from([point_name(disk), request_name(disk)]))
        if empty:
            if path.exists():
                path.write_bytes(b"")
        else:
            path.unlink(missing_ok=True)

    @precondition(lambda self: "junk" in self.enabled)
    @rule(count=st.integers(1, READS + 2), unreadable_too=st.booleans())
    @guarded
    def junk_piles_up_ahead(self, count: int, unreadable_too: bool) -> None:
        self.junk_arrives(count, unreadable_too)

    @precondition(lambda self: "retire" in self.enabled and len(self.in_use) > 1)
    @rule(data=st.data())
    @guarded
    def the_owner_retires_a_disk(self, data: st.DataObject) -> None:
        disk = data.draw(st.sampled_from(self.in_use))
        step = data.draw(st.sampled_from(STEPS)) if "persist" in self.enabled else None
        self.retire(disk, step)

    @precondition(lambda self: "retire" in self.enabled and len(self.in_use) < len(DISKS))
    @rule(data=st.data())
    @guarded
    def the_owner_brings_a_disk(self, data: st.DataObject) -> None:
        """A retired disk comes back, or the spare one comes in: also a third one before
        another is retired, which the server refuses until there is room."""
        self.bring(data.draw(st.sampled_from([d for d in DISKS if d not in self.in_use])))

    @precondition(lambda self: "stuck_resync" in self.enabled)
    @rule(data=st.data())
    @guarded
    def an_observation_stuck_and_a_resync(self, data: st.DataObject) -> None:
        self.stuck_observation_then_resync(data.draw(st.sampled_from(self.in_use)))

    @precondition(lambda self: "counter_ahead" in self.enabled)
    @rule(data=st.data())
    @guarded
    def a_counter_ahead_of_its_publication(self, data: st.DataObject) -> None:
        self.counter_ahead(data.draw(st.sampled_from(self.in_use)), data.draw(st.booleans()))

    @precondition(lambda self: "request_open" in self.enabled)
    @rule(data=st.data())
    @guarded
    def a_request_left_open(self, data: st.DataObject) -> None:
        self.request_left_open(data.draw(st.sampled_from(self.in_use)))

    @precondition(lambda self: "point_lost" in self.enabled)
    @rule(data=st.data(), every_copy=st.booleans())
    @guarded
    def a_point_lost(self, data: st.DataObject, every_copy: bool) -> None:
        self.the_disk_loses_its_point(data.draw(st.sampled_from(self.in_use)), every_copy)

    @precondition(lambda self: "older_damaged" in self.enabled)
    @rule(data=st.data())
    @guarded
    def an_older_copy_damaged_behind_a_newer_one(self, data: st.DataObject) -> None:
        self.older_copy_damaged_behind(data.draw(st.sampled_from(self.in_use)))

    # -- R3: at the end of every sequence ------------------------------------------------
    def _unsettled(self) -> str | None:
        """What still keeps the system from its place, or None."""
        state = self._loaded()
        for disk in self.in_use:
            pc, record = self.pcs[disk], state["discos"].get(disk)
            if pc.blocked:
                return f"R3: the PC of {disk[:1]} is still blocked"
            if record is None:
                return f"R3: {disk[:1]} is not admitted"
            for generation in self.s.conn.generations:
                pair = state["pares"].get(f"{generation}|{disk}") or {}
                if not (pair.get("valido") and pair.get("verificado")):
                    return f"R3: a generation is not verified now on {disk[:1]}"
            name = restorable(
                pc.files, lambda k, pc=pc: sha(pc.files[k].data), self.catalog.register
            )
            expected = (
                None
                if name is None
                else {"copia": name, "hora": externo.copy_time(name).isoformat()}
            )
            if record.get("punto") != expected:
                return f"R3: the point of {disk[:1]} is not what its bytes can restore"
            observation = self.s.receipts / point_name(disk)
            if not observation.exists() or record.get("sha256_observacion") != sha(
                observation.read_bytes()
            ):
                return f"R3: the last observation of {disk[:1]} is not the accepted one"
            if record.get("resincronizacion"):
                return f"R3: a request of {disk[:1]} left open"
        for disk in set(state["discos"]) - set(self.in_use):
            return f"R3: {disk[:1]} admitted while not in use"
        if state.get("ilegibles"):
            return "R3: something left unread"
        for path in self.s.receipts.iterdir():
            if path.name.startswith("."):
                return f"R3: {path.name} left half sent"
            if (state["procesados"].get(path.name) or {}).get("sello") != externo._identity(path):
                return f"R3: {path.name} not processed as it stands"
        self.durable = state
        for name in ("discos.json", "procesados.json", "generaciones.json"):
            published = json.loads((self.s.base / "publico" / name).read_text("utf-8"))
            if canonical(published) != canonical(self.projection(name)):
                return f"R3: {name} is not the saved state"
        published = {p.name for p in (self.s.base / "publico").glob("desafio_*.json")}
        if published != {f"desafio_{i}.json" for i in self._challenges(state)}:
            return "R3: the challenges are not the pending ones"
        return None

    def _drain(self) -> None:
        """The server runs as often as its queue needs at READS a run, plus two."""
        for _ in range(math.ceil(len(os.listdir(self.s.receipts)) / READS) + 2):
            self.run()

    def recover(self) -> None:
        """R3. The faults stop, and the owner retires the disk plugged in too many, if any.
        The server works through its queue; then, in each round, every disk in use visits
        (the first round with a full check) and the server works through its queue again.
        The longest chains of the protocol take two rounds, and they run side by side: a
        request answered, then the observation it allows; a receipt, then the answer to its
        challenge; a retired disk's receipt, which admits it, then the answer. One more
        round is margin."""
        self.every_fault_stops()
        while len(self.in_use) > externo.MAX_DISKS:
            assert self.retire(self.in_use[0]), "R3: a retirement without faults fails"
        self._drain()
        problem: str | None = "R3: not tried"
        for round_ in range(ROUNDS):
            for disk in list(self.in_use):
                self.visit(disk, Visit(full=round_ == 0))
                self._drain()
            problem = self._unsettled()
            note(f"after round {round_ + 1}: {problem}")
            if problem is None:
                note(f"recovered in {round_ + 1} rounds")
                return
        raise AssertionError(problem)


TestExternalDisk = ExternalDisk.TestCase
TestExternalDisk.settings = settings(
    max_examples=int(os.environ.get("KBOT_MODEL_EXAMPLES", "60")),
    stateful_step_count=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


# -- the fixed traces: the chains of the four regressions the random search missed -------------
D, E = DISKS[0], DISKS[1]


def trace(*steps: tuple[Any, ...]) -> None:
    machine = ExternalDisk()
    machine.started = True
    try:
        for name, *args in steps:
            machine.sound = False
            getattr(machine, name)(*args)
            machine.public_files_come_only_from_publications()
    finally:
        machine.teardown()


def test_trace_e4c3_21_no_answer_while_an_observation_is_unsettled() -> None:
    """Observation 2 unreadable, the references lost and a request; then the observation
    recovers while discos.json still cannot be published. R8 checks every answer."""
    trace(
        ("run",),
        ("visit", D),
        ("run",),
        ("stuck_observation_then_resync", D),
        ("lasting", "eio", point_name(D)),
        ("lasting", "unpublished", "discos.json"),
        ("run",),
        ("blind_visit", D, frozenset({"obs"})),
        ("run",),
    )


def test_trace_e4c3_20_the_unreadable_never_hold_back_the_readable() -> None:
    """More unreadable files ahead than reads per run, and a sound observation behind."""
    trace(
        ("junk_arrives", READS + 1, True),
        ("run",),
        ("visit", D),
        ("run",),
        ("run",),
    )


def test_trace_e4c3_16_the_closing_goes_before_every_observation() -> None:
    """A request open in recibos/ whose download fails, and a number reliable by another
    way: the observation read back."""
    trace(
        ("run",),
        ("visit", D),
        ("run",),
        ("request_left_open", D),
        ("visit", D),
        ("run",),
    )


@pytest.mark.parametrize("reserved", [True, False], ids=["reserved numbers", "lost downloads"])
def test_trace_e4c3_16_a_blocked_visit_keeps_no_number(reserved: bool) -> None:
    """The server's counter far ahead of what the PC can see (numbers reserved by cut visits
    and one acceptance unpublished, or failed downloads), the state lost: the blocked visit
    keeps no number, so the next one cannot reuse an accepted one."""
    trace(
        ("run",),
        ("visit", D),
        ("run",),
        ("counter_ahead", D, reserved),
        ("visit", D),
        ("visit", D),
        ("run",),
        ("visit", D),
    )


RETIREMENT_WITH_MIXED_RECEIPTS = (
    ("run",),
    ("the_server_archives_another_generation",),
    ("run",),
    ("visit", D),
    ("run",),
    ("visit", D),
    ("run",),
    ("visit", D, Visit(full=True)),  # both receipts sent again, not read yet
    ("retire", D),  # ... and so in recibos/ at the retirement
    ("bring", D),
    ("visit", D, Visit(full=True, cut_before=f"recibo_{SECOND}.json")),  # only one replaced
    ("lasting", "eio", RECEIPT),  # ... and that one cannot be read
    ("run",),
)


def test_trace_e4c3_26_a_retired_disk_comes_back_only_by_a_later_receipt() -> None:
    """Two generations; at the retirement both receipts are pending; afterwards only one is
    replaced, and it cannot be read. The other, old, must not admit the disk (R7 names the
    very receipt that admits it); the new one, once readable, does."""
    trace(*RETIREMENT_WITH_MIXED_RECEIPTS)


# -- the rules catch what they must: wrong bytes, wrong reads, a wrong admission ---------------
@contextlib.contextmanager
def tampered(prefix: str, change: Callable[[dict[str, Any]], None]) -> Iterator[None]:
    """The PC writes other bytes for the first file it sends whose name starts so."""
    real = Path.write_bytes
    done = []

    def writing(path: Path, data: Any) -> int:
        if path.name.startswith(f".subiendo-{prefix}") and data and not done:
            document = json.loads(data)
            change(document)
            data = dumps(document)
            done.append(path.name)
        return real(path, data)

    with mock.patch.object(Path, "write_bytes", writing):
        yield
    assert done, "nothing was tampered with"


def _dependency(document: dict[str, Any], index: int) -> dict[str, Any]:
    return document["dependencias"][index]


WRONG = {
    "observation without a dependency": ("recibo_punto_", lambda d: d["dependencias"].pop()),
    "observation with another dependency": (
        "recibo_punto_",
        lambda d: _dependency(d, 0).update(sha256="0" * 64),
    ),
    "observation with one dependency more": (
        "recibo_punto_",
        lambda d: d["dependencias"].append(
            {"copia": "dia-2026-11-09", "sha256": "1" * 64, "sha256_manifiesto": "2" * 64}
        ),
    ),
    "observation with another manifest": (
        "recibo_punto_",
        lambda d: d.update(sha256_manifiesto="0" * 64),
    ),
    "observation with another dump": ("recibo_punto_", lambda d: d.update(sha256="0" * 64)),
    "answer with another hash": ("respuesta_", lambda d: d["sha256"].__setitem__(0, "0" * 64)),
    "receipt with another hash": (
        f"recibo_{GENERATION}",
        lambda d: d["archivos"][0].update(sha256="0" * 64),
    ),
}


@pytest.mark.parametrize("wrong", sorted(WRONG))
def test_r6_fails_at_the_first_wrong_send(wrong: str) -> None:
    """Each wrong payload fails R6 when it is about to go in place, before any later visit
    could repair it."""
    machine = ExternalDisk()
    try:
        machine.catalog.new_day()  # a hot copy that fixes a day copy
        machine.run()
        machine.visit(D)
        machine.run()  # admitted; a challenge pending
        prefix, change = WRONG[wrong]
        with pytest.raises(AssertionError, match="R6"), tampered(prefix, change):
            machine.visit(D)
    finally:
        machine.sound = False
        machine.teardown()


def test_r5_fails_on_more_reads_than_the_budget() -> None:
    machine = ExternalDisk()
    try:
        machine.junk_arrives(6, False)
        with pytest.raises(AssertionError, match="R5"), mock.patch.object(externo, "PER_RUN", 8):
            machine.run()
    finally:
        machine.sound = False
        machine.teardown()


def test_r5_fails_on_reads_out_of_order() -> None:
    machine = ExternalDisk()

    def backwards(items: Any, **kwargs: Any) -> list[Any]:
        return list(reversed(sorted(items, **kwargs)))

    try:
        machine.junk_arrives(6, False)
        with (
            pytest.raises(AssertionError, match="R5"),
            mock.patch.object(externo, "sorted", backwards, create=True),
        ):
            machine.run()
    finally:
        machine.sound = False
        machine.teardown()


def test_r7_fails_when_an_old_receipt_admits_a_retired_disk() -> None:
    """The trace of E4C3-26 with the verifier's barrier emptied after the retirement: the old
    receipt admits the disk, and R7 fails on it, although another receipt was put after."""
    machine = ExternalDisk()
    try:
        steps = list(RETIREMENT_WITH_MIXED_RECEIPTS)
        for name, *args in steps[:-1]:
            getattr(machine, name)(*args)
        path = machine.s.base / "privado" / "estado.json"
        state = json.loads(path.read_text("utf-8"))
        state["retirados"][D]["barrera"] = []
        path.write_text(json.dumps(state), encoding="utf-8")
        with pytest.raises(AssertionError, match="R7: admitted again by a receipt there"):
            machine.run()
    finally:
        machine.sound = False
        machine.teardown()


RETIREMENT_WITHOUT_ITS_LAST_FSYNC = (
    ("run",),
    ("visit", D),
    ("run",),
    ("visit", D),
    ("run",),
    ("visit", D, Visit(full=True)),  # the receipt sent again, not read yet
    ("retire", D, ("fsync_directory", 2)),  # in place, its directory not fsynced
)


def test_trace_e4c3_31_a_retirement_in_place_without_its_last_fsync() -> None:
    """The retirement is saved but its last fsync fails, so the owner sees it fail; the next
    run confirms it. The receipt pending at the retirement must not admit the disk; a later
    one, from the owner's next visit, does."""
    trace(*RETIREMENT_WITHOUT_ITS_LAST_FSYNC, ("run",))


def test_r7_keeps_the_fence_of_a_retirement_not_known_durable() -> None:
    """The same, with the verifier's barrier emptied: R7 still holds the fence the model
    took, and fails on the old receipt."""
    machine = ExternalDisk()
    try:
        for name, *args in RETIREMENT_WITHOUT_ITS_LAST_FSYNC:
            getattr(machine, name)(*args)
        path = machine.s.base / "privado" / "estado.json"
        state = json.loads(path.read_text("utf-8"))
        state["retirados"][D]["barrera"] = []
        path.write_text(json.dumps(state), encoding="utf-8")
        with pytest.raises(AssertionError, match="R7: admitted again by a receipt there"):
            machine.run()
    finally:
        machine.sound = False
        machine.teardown()


@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "stale fingerprint"])
def test_r6_holds_a_full_check_to_the_bytes(stale: bool) -> None:
    """A hot copy changes without changing size nor time. A full check sees it and fetches
    the copy again; one that reused the cached fingerprint would announce a copy its bytes
    no longer restore, and R6 fails at that very send."""
    machine = ExternalDisk()
    real = Pc._digest

    def reused(pc: Pc, key: str, fresh: bool) -> str:
        known = key in pc.cache and pc.cache[key][0] == pc.files[key].stamp()
        return pc.cache[key][1] if known else real(pc, key, fresh)

    try:
        machine.run()
        machine.visit(D)
        machine.run()
        pc = machine.pcs[D]
        [dump] = [k for k in pc.files if k.startswith("copias/caliente-") and k.endswith(".age")]
        old = pc.files[dump]
        damaged = bytes([old.data[0] ^ 0xFF]) + old.data[1:]
        pc.files[dump] = File(damaged, old.version, (*old.under_stamp, sha(damaged)))
        if stale:
            with (
                pytest.raises(AssertionError, match="R6"),
                mock.patch.object(Pc, "_digest", reused),
            ):
                machine.visit(D, Visit(full=True))
        else:
            machine.visit(D, Visit(full=True))
            assert any("~" in f for f in folders(pc.files))  # fetched again, apart
    finally:
        machine.sound = False
        machine.teardown()


def _hot_dump(pc: Pc, day: int) -> str:
    [key] = [k for k in pc.files if k.startswith(f"copias/{hot_copy(day)}") and k.endswith(".age")]
    return key


def _damage_unseen(pc: Pc, key: str) -> None:
    old = pc.files[key]
    damaged = bytes([old.data[0] ^ 0xFF]) + old.data[1:]
    pc.files[key] = File(damaged, old.version, (*old.under_stamp, sha(damaged)))


def test_trace_e4c3_32_a_full_check_that_cannot_save_its_cache() -> None:
    """A hot copy changes keeping size and time and is gone from the server; the full check
    that sees it is cut before saving its cache. The first ordinary retry checks everything
    again (R6 at its start) and never announces the damaged copy (R6 at its send)."""
    machine = ExternalDisk()
    machine.started = True
    try:
        machine.run()
        machine.visit(D)
        machine.run()
        machine.catalog.new_day()
        machine.catalog.new_day()  # the server keeps only the last two days: day 1 is gone
        _damage_unseen(machine.pcs[D], _hot_dump(machine.pcs[D], 1))
        machine.lasting("downloads", "fail")  # and nothing newer arrives
        machine.visit(D, Visit(full=True, cut_before_cache=True))
        machine.run()
        machine.visit(D)  # the first ordinary retry
        machine.run()
    except BaseException:
        machine.sound = False
        raise
    finally:
        machine.teardown()


@pytest.mark.parametrize("kept", [False, True], ids=["only what it computed", "older kept"])
def test_r6_after_a_full_check_no_older_fingerprint_is_trusted(kept: bool) -> None:
    """An older hot copy changes keeping size and time. The full check finds a newer one
    restorable first and does not need to look at it. Later the newer one is lost: the
    older one is fetched no more, and the visit must not take it for whole. A cache that kept
    the older fingerprint across the full check would, and R6 fails at that send."""
    machine = ExternalDisk()
    try:
        machine.run()
        machine.visit(D)  # hot copy 1, hashed and cached
        machine.run()
        machine.catalog.new_day()
        machine.visit(D)  # hot copy 2
        machine.run()
        pc = machine.pcs[D]
        _damage_unseen(pc, _hot_dump(pc, 1))
        if kept:
            with mock.patch.object(Pc, "_cache_to_save", lambda pc: dict(pc.cache)):
                machine.visit(D, Visit(full=True))
        else:
            machine.visit(D, Visit(full=True))
        machine.run()
        machine.the_disk_loses_its_point(D, every_copy=False)  # hot copy 2, and no download
        if kept:
            with pytest.raises(AssertionError, match="R6"):
                machine.visit(D)
        else:
            machine.visit(D)
            assert json.loads((machine.s.receipts / point_name(D)).read_bytes())["copia"] is None
    finally:
        machine.sound = False
        machine.teardown()
