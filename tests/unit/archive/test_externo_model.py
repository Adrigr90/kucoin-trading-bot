"""The external disk under random combinations of faults (02 §13.1, point 4, E4c-3; the
rules of 30 Nov 2026).

A Hypothesis state machine drives the real verifier and a model of the protocol of
tools/pc/sincronizar.ps1 (the real script runs in tests/unit/pc and tests/db): visits of the
PC and runs of the server, with any of the faults the reviews found, in any order and any
number. After every step it checks the safety rules; a ``settle`` step stops the faults and
checks that everything comes back.

The rules:

- R1. Nothing is announced before it is saved: every acknowledgement in procesados.json,
  every published challenge and the counter of discos.json come from a state the verifier
  saved and confirmed (E4C3-09).
- R2. The counter of accepted observations never goes back, and the accepted point is the
  one of the observation the PC sent with that number: never an older one, never invented
  (E4C3-10, E4C3-16 and E4C3-21).
- R3. Once the faults stop, within a few visits and runs: the PC is not blocked, the point
  of the server is the newest hot copy the disk holds complete (or none), the generation is
  verified outside, and nothing is left unread (E4C3-10, E4C3-16, E4C3-17, E4C3-20 and
  E4C3-21).
- R4. The PC never puts in place an observation with a number the server has already
  accepted, even privately and unpublished: a used number would be refused and the server
  would keep a point the disk may have lost (E4C3-16 and E4C3-21).
- R5. What can be read is processed even while other files cannot: the observation of the
  disk, readable, is processed within three runs in a row that complete (a run that cannot
  save or publish stops before its work, by design), whatever lies unreadable before it in
  the queue (E4C3-13 and E4C3-20). The reads per run are lowered to one, so that the
  queue fills.

The faults: on the PC, the loss of its state, a failed download of each of its references,
a connection cut at any command of the batch (also inside a put, after emptying its
target), and a cut before its last save; on the server, a failure at each step of saving
its state, a failure to publish each public file, and read errors (EIO) on any file of
recibos/; around them, the disk gaining or losing hot copies, and its observation file on
the server lost or emptied.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest import mock

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

from kbot.archive import externo
from kbot.upload import durable
from tests.unit.archive.test_externo import (
    GENERATION,
    PrivateStepFails,
    Setup,
    manifest_of,
    register,
)

DISK = "d" * 32
POINT_NAME = f"recibo_punto_{DISK}.json"
REQUEST_NAME = f"resincronizar_{DISK}.json"
PUBLIC = ("discos.json", "procesados.json", "generaciones.json", "desafio")
# The kinds of fault. Each sequence enables a few of them and uses those often (swarm
# testing): rare combinations of the same few faults come up far more than with all of them
# drawn at once. Disk errors, publication failures and failed downloads last until they are
# switched off, as on a real machine.
LASTING = {
    "eio": (POINT_NAME, REQUEST_NAME, f"recibo_{GENERATION}.json"),
    "unpublished": PUBLIC,
    "fail_get": ("obs", "req", "discos"),
}
ONCE = ("state_loss", "cut", "cut_before_save", "persist", "obs_damaged")
KINDS = tuple(sorted(LASTING)) + ONCE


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


class Pc:
    """The protocol of tools/pc/sincronizar.ps1, step by step, over the folders of the
    server: what it reads, how it numbers its observation, what it deletes, what it sends
    and in which order, and what it keeps on the disk."""

    def __init__(self, s: Setup) -> None:
        self.s = s
        self.estado: dict[str, Any] | None = None  # .kbot-estado.json; None if lost
        self.new_marker = True  # .kbot-disco is written in the first visit
        self.complete: list[str] = []  # hot copies complete on the disk, oldest first
        self.nonces = 0
        self.sent: dict[int, str | None] = {}  # number -> copy of each observation put in place
        self.blocked = False
        self.accepted = 0  # the highest number the server ever accepted, saved or not

    def _public(self, name: str) -> Any:
        try:
            return json.loads((self.s.base / "publico" / name).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _own(self, name: str, failed: bool) -> tuple[Any, bytes | None]:
        if failed:
            return None, None
        try:
            data = (self.s.receipts / name).read_bytes()
        except OSError:
            return None, None
        try:
            return json.loads(data), data
        except ValueError:
            return False, data  # there, but unreadable

    def visit(
        self,
        fail_get: frozenset[str],
        cut_at: int | None,
        cut_before_save: bool,
    ) -> None:
        new_marker, self.new_marker = self.new_marker, False
        procesados = self._public("procesados.json")
        indice = self._public("generaciones.json")
        if procesados is None or indice is None:
            return  # the first batch of the visit fails: nothing more happens
        discos = None if "discos" in fail_get else self._public("discos.json")
        estado = self.estado or {}
        local = int(estado.get("secuencia") or 0)
        subidos = dict(estado.get("subidos") or {})
        mine = (discos or {}).get(DISK) or {}
        observada = int(mine.get("observacion") or 0)
        aceptada = mine.get("sha256")
        ultima, _ = self._own(POINT_NAME, "obs" in fail_get)
        enviada, remote_ok = 0, False
        if isinstance(ultima, dict) and ultima.get("disco") == DISK and "secuencia" in ultima:
            enviada, remote_ok = int(ultima["secuencia"]), True
        pending = estado.get("resincronizar")
        if not pending:
            peticion, _ = self._own(REQUEST_NAME, "req" in fail_get)
            if isinstance(peticion, dict) and peticion.get("disco") == DISK:
                pending = peticion.get("nonce")
        resynced = bool(pending) and mine.get("resincronizacion") == pending
        reliable = local > 0 or remote_ok or new_marker or resynced
        if reliable:
            pending = None
        elif not pending:
            self.nonces += 1
            pending = f"{self.nonces:032x}"
        number = max(observada, local, enviada) + 1
        del aceptada  # only for the warning of the script
        out: dict[str, bytes] = {}
        pendientes = [g for g in indice if DISK not in g.get("verificada_en_discos", [])]
        for g in pendientes:
            receipt = self.s.receipt(disk=DISK)
            out[f"recibo_{g['generacion']}.json"] = json.dumps(receipt).encode()
        entire = {g["generacion"] for g in pendientes}
        for path in sorted((self.s.base / "publico").glob("desafio_*.json")):
            try:
                challenge = json.loads(path.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            if challenge.get("disco") == DISK and challenge.get("generacion") in entire:
                out[f"respuesta_{challenge['id']}.json"] = json.dumps(
                    self.s.answer(challenge) | {"disco": DISK}
                ).encode()
        if reliable:
            out[POINT_NAME] = json.dumps(self._observation(number)).encode()
            out[REQUEST_NAME] = json.dumps(
                {"tipo": "resincronizar", "disco": DISK, "nonce": None}
            ).encode()
        else:
            out[REQUEST_NAME] = json.dumps(
                {"tipo": "resincronizar", "disco": DISK, "nonce": pending}
            ).encode()
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in out.items()}
        batch: list[tuple[str, str]] = [("rm*", "")]
        for name, sha in sorted(procesados.items()):
            if subidos.get(name) == sha and name not in out and name != POINT_NAME:
                batch.append(("rm", name))
        order = sorted(out, key=lambda n: (not n.startswith("resincronizar_"), n))
        for name in order:
            batch += [("put", name), ("rename", name)]
        subidos.update(hashes)
        self.estado = {
            "secuencia": number if reliable else None,
            "resincronizar": pending,
            "subidos": subidos,
        }
        self.blocked = not reliable
        for index, (command, name) in enumerate(batch):
            receipts = self.s.receipts
            if cut_at == index and command != "put":
                return  # the connection is cut before this command
            if command == "rm*":
                for leftover in receipts.glob(".subiendo-*"):
                    leftover.unlink()
            elif command == "rm":
                (receipts / name).unlink(missing_ok=True)
            elif command == "put":
                temporary = receipts / f".subiendo-{name}"
                temporary.write_bytes(b"")  # emptied first, as OpenSSH does
                if cut_at == index:
                    return
                temporary.write_bytes(out[name])
            else:
                if name == POINT_NAME:
                    assert number > self.accepted, "R4: a number the server already accepted"
                os.replace(receipts / f".subiendo-{name}", receipts / name)
                if name == POINT_NAME:
                    self.sent[number] = json.loads(out[name])["copia"]
        present = {p.name for p in self.s.receipts.iterdir() if not p.name.startswith(".")}
        if cut_before_save:
            return
        self.estado = {
            "secuencia": number if reliable else None,
            "resincronizar": pending,
            "subidos": {n: h for n, h in subidos.items() if n in present},
        }

    def _observation(self, number: int) -> dict[str, Any]:
        if not self.complete:
            return {
                "tipo": "punto",
                "disco": DISK,
                "secuencia": number,
                "copia": None,
                "sin_errores": True,
            }
        name = self.complete[-1]
        dump, manifest = name.encode(), manifest_of(name, [])
        return {
            "tipo": "punto",
            "disco": DISK,
            "secuencia": number,
            "copia": name,
            "sha256": hashlib.sha256(dump).hexdigest(),
            "sha256_manifiesto": hashlib.sha256(manifest).hexdigest(),
            "manifiesto_base64": base64.b64encode(manifest).decode(),
            "dependencias": [],
            "sin_errores": True,
        }


class ExternalDisk(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.folder = Path(tempfile.mkdtemp(prefix="kbot-modelo-"))
        self.s = Setup(self.folder)
        self.pc = Pc(self.s)
        self.hot = 0
        self.enabled: frozenset[str] = frozenset()
        self.lasting: dict[str, set[str]] = {"eio": set(), "unpublished": set(), "fail_get": set()}
        self.saved_acks: set[tuple[str, str | None]] = set()
        self.saved_challenges: set[str] = set()
        self.saved_counter = 0
        self.max_counter = 0
        self.unprocessed_runs = 0  # runs in a row with the observation readable but not read
        self.reads = mock.patch.object(externo, "PER_RUN", 1)
        self.reads.start()

    def teardown(self) -> None:
        self.reads.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    @initialize(enabled=st.frozensets(st.sampled_from(KINDS), min_size=1, max_size=5))
    def choose_the_faults(self, enabled: frozenset[str]) -> None:
        self.enabled = enabled

    # -- the server -----------------------------------------------------------------------
    def _run(self, persist: str | None = None) -> None:
        eio = frozenset(self.lasting["eio"])
        before = self._visible_state()
        self.s.ops = PrivateStepFails(persist) if persist else durable.REAL
        completed = False
        try:
            with unreadable(eio), unpublishable(frozenset(self.lasting["unpublished"])):
                self.s.run()
            completed = True
        except durable.PersistenceError:
            pass  # a run that cannot save or publish stops, and nothing is lost
        finally:
            self.s.ops = durable.REAL
        # What the run confirmed durable may be announced: the state it found, when its
        # confirmation could fsync, and the state it saved, when nothing failed in saving.
        if persist not in ("fsync_file", "fsync_directory"):
            self._durable(before)
        after = self._visible_state()
        if persist is None:
            self._durable(after)
        if after:
            record = after["discos"].get(DISK) or {}
            self.pc.accepted = max(self.pc.accepted, int(record.get("observacion", 0)))
        # R1 and R2 after each run, not only after each step: a later run of the same step
        # could otherwise hide what an earlier one did.
        self.nothing_is_announced_before_it_is_saved()
        self.the_point_is_never_older_nor_invented()
        self._check_progress(eio, after, completed)

    def _check_progress(
        self, eio: frozenset[str], state: dict[str, Any] | None, completed: bool
    ) -> None:
        path = self.s.receipts / POINT_NAME
        if not completed:
            return  # a run that could not save or publish stops before its work, by design
        if POINT_NAME in eio or not path.exists() or not state:
            self.unprocessed_runs = 0
            return
        if (state["procesados"].get(POINT_NAME) or {}).get("sello") == externo._identity(path):
            self.unprocessed_runs = 0
            return
        self.unprocessed_runs += 1
        assert self.unprocessed_runs <= 3, "R5: the observation, readable, is never read"

    def _visible_state(self) -> dict[str, Any] | None:
        try:
            return self.s.state()
        except (OSError, ValueError):
            return None

    def _durable(self, state: dict[str, Any] | None) -> None:
        if not state:
            return
        self.saved_acks |= {(n, e.get("sha256")) for n, e in state["procesados"].items()}
        self.saved_challenges |= {
            p["desafio"]["id"] for p in state["pares"].values() if p.get("desafio")
        }
        record = state["discos"].get(DISK) or {}
        self.saved_counter = max(self.saved_counter, int(record.get("observacion", 0)))

    @rule(data=st.data(), times=st.integers(min_value=1, max_value=4))
    def server_runs(self, data: st.DataObject, times: int) -> None:
        """Several runs in a row, as the timer runs every 15 minutes and the PC visits once
        a week: the faults that need runs without a visit in between come up."""
        for _ in range(times):
            persist = None
            if "persist" in self.enabled:
                persist = data.draw(
                    st.sampled_from([None, "write", "fsync_file", "rename", "fsync_directory"])
                )
            self._run(persist)

    # -- the PC ---------------------------------------------------------------------------
    @rule(data=st.data())
    def pc_visits(self, data: st.DataObject) -> None:
        cut_at = None
        if "cut" in self.enabled:
            cut_at = data.draw(st.one_of(st.none(), st.integers(min_value=0, max_value=12)))
        cut_before_save = "cut_before_save" in self.enabled and data.draw(st.booleans())
        self.unprocessed_runs = 0
        self.pc.visit(frozenset(self.lasting["fail_get"]), cut_at, cut_before_save)

    @precondition(lambda self: bool(set(LASTING) & self.enabled))
    @rule(data=st.data())
    def a_lasting_fault_starts_or_stops(self, data: st.DataObject) -> None:
        group = data.draw(st.sampled_from(sorted(set(LASTING) & self.enabled)))
        what = data.draw(st.sampled_from(LASTING[group]))
        self.lasting[group] ^= {what}

    @precondition(lambda self: "state_loss" in self.enabled)
    @rule()
    def pc_loses_its_state(self) -> None:
        self.pc.estado = None

    @precondition(lambda self: "state_loss" in self.enabled)
    @rule(failed=st.frozensets(st.sampled_from(["obs", "req", "discos"]), min_size=1))
    def pc_visits_blind(self, failed: frozenset[str]) -> None:
        """A visit of a PC that lost its state and cannot download some of its references:
        the path to a request of resynchronization, and to the deepest faults."""
        self.pc.estado = None
        self.unprocessed_runs = 0
        self.pc.visit(frozenset(self.lasting["fail_get"]) | failed, None, False)

    @rule()
    def disk_gains_a_hot_copy(self) -> None:
        if self.hot >= 30:
            return
        self.hot += 1
        name = f"caliente-202611{self.hot:02d}T004000Z"
        register(self.s, name, name.encode(), manifest_of(name, []))
        self.pc.complete.append(name)

    @rule()
    def disk_loses_its_newest_hot_copy(self) -> None:
        if self.pc.complete:
            self.pc.complete.pop()

    @precondition(lambda self: "obs_damaged" in self.enabled)
    @rule(empty=st.booleans())
    def observation_file_damaged_on_the_server(self, empty: bool) -> None:
        path = self.s.receipts / POINT_NAME
        if empty:
            if path.exists():
                path.write_bytes(b"")
        else:
            path.unlink(missing_ok=True)

    # -- R1 and R2, after every step --------------------------------------------------------
    @invariant()
    def nothing_is_announced_before_it_is_saved(self) -> None:
        public = self.s.base / "publico"
        try:
            acks = json.loads((public / "procesados.json").read_text("utf-8"))
        except (OSError, ValueError):
            acks = {}
        assert set(acks.items()) <= self.saved_acks, "R1: an acknowledgement never saved"
        for path in public.glob("desafio_*.json"):
            identifier = path.name[len("desafio_") : -len(".json")]
            assert identifier in self.saved_challenges, "R1: a challenge never saved"
        try:
            discos = json.loads((public / "discos.json").read_text("utf-8"))
        except (OSError, ValueError):
            discos = {}
        published = int((discos.get(DISK) or {}).get("observacion", 0))
        assert published <= self.saved_counter, "R1: a counter never saved"

    @invariant()
    def the_point_is_never_older_nor_invented(self) -> None:
        record = (self._visible_state() or {}).get("discos", {}).get(DISK)
        if not record:
            return
        counter = int(record.get("observacion", 0))
        assert counter >= self.max_counter, "R2: the counter went back"
        self.max_counter = counter
        self.pc.accepted = max(self.pc.accepted, counter)
        if counter:
            point = record.get("punto")
            assert counter in self.pc.sent, "R2: a number the PC never put in place"
            assert (point or {}).get("copia") == self.pc.sent[counter], "R2: not its point"

    # -- R3, once the faults stop -------------------------------------------------------------
    def _settled(self) -> bool:
        state = self._visible_state() or {}
        record = state.get("discos", {}).get(DISK)
        expected = self.pc.complete[-1] if self.pc.complete else None
        return (
            not self.pc.blocked
            and record is not None
            and (record.get("punto") or {}).get("copia") == expected
            and "verificado_fuera" in self.s.conn.states[GENERATION]
            and not state.get("ilegibles")
        )

    @rule()
    def settle(self) -> None:
        for group in self.lasting.values():
            group.clear()
        for _ in range(8):
            for _ in range(5):  # one read per run: enough runs for a whole visit
                self._run()
            self.unprocessed_runs = 0
            self.pc.visit(frozenset(), None, False)
            for _ in range(5):
                self._run()
            if self._settled():
                return
        state = self._visible_state() or {}
        record = state.get("discos", {}).get(DISK)
        assert not self.pc.blocked, "R3: the PC is still blocked"
        assert record is not None, "R3: the disk is not admitted"
        expected = self.pc.complete[-1] if self.pc.complete else None
        assert (record.get("punto") or {}).get("copia") == expected, "R3: the point"
        assert "verificado_fuera" in self.s.conn.states[GENERATION], "R3: not verified"
        assert not state.get("ilegibles"), "R3: something left unread"


TestExternalDisk = ExternalDisk.TestCase
TestExternalDisk.settings = settings(
    max_examples=int(os.environ.get("KBOT_MODEL_EXAMPLES", "60")),
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
