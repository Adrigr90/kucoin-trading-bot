"""The fault model of the restore (02 §13.1, point 4, E4c-4a, point 8), checked by a
Hypothesis machine with the real orchestrator and the real life of a request (``pedidos``)
on the server of ``world``.

The faults, combined in one run or across runs:
- the server cut at any point of a run: preparing, restoring (before or after the restorer
  writes its result), confirming, cleaning, publishing; the next boot recovers;
- the disk full during the preparation, or room only for a sample;
- requests repeated, several at once, still uploading, or with inputs changed: a dump with a
  bit changed, a day copy that the hot copy does not pin, a file the request does not list;
- a restorer that says ``completa`` whatever it ran.

The rules:
- **R1:** nothing plain that was not authenticated reaches the restore: every dump and
  manifest of the plan is one the register vouches for, every Parquet file is an archived
  one, and all of them are root's own copies;
- **R2:** a ``completa`` is a complete restore that its restorer finished; a ``parcial``
  never counts as complete;
- **R3:** after a run, or after a cut and the recovery, every state is terminal; a terminal
  state never changes; nothing is ``completa`` without having finished;
- **R4:** nothing plain remains after a confirmation or a recovery, and nothing is published
  while something plain of its run remains;
- **R5:** a run that saw the free space under the floor never restores;
- **R6:** each request is restored once at most.

Each mutant at the end breaks one of them. The machine has to catch it on a fixed trace of its
own rules, which passes without the mutant: the search itself runs without mutants."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import hypothesis.strategies as st
import pytest
from hypothesis import HealthCheck, settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from kbot.restore import inputs, orchestrator, pedidos
from tests.unit.restore.world import GENERATED, GENERATIONS, GLOBALS, HOT, Cut, FakeRunner, World

POINTS = (
    "none",
    "preparing",
    "before the result",
    "after the result",
    "confirming",
    "cleaning",
    "publishing",
)
VARIANTS = (
    "good",
    "good",  # twice: most requests of the owner are well formed
    "changed hot",
    "changed day",
    "unpinned day",
    "extra file",
    "still uploading",
    "repeated",
)
REFUSED = {"changed hot", "changed day", "unpinned day", "extra file"}


@contextmanager
def _unlocked(path: Path, wait: bool) -> Iterator[bool]:
    yield True  # one process: the lock itself is checked in test_orchestrator.py


class Restore(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.root = Path(tempfile.mkdtemp(prefix="kbot_restauracion_"))
        self.world = World(self.root, tables=("candles", "depth_metrics"))
        backups = self.world.server.backups
        self.world._copy(backups, "dia-2026-11-23", "dia_sellado", dia="2026-11-23")
        self.runner = FakeRunner(self.world)
        self.counter = 0
        self.kinds: dict[str, str] = {}
        self.terminal: dict[str, tuple[str, list[Any]]] = {}  # its state and its history
        self.offered: dict[str, str] = {}  # what the readers of the server have seen
        self.seen: dict[str, str] = {}  # what the PC has seen
        self.violations: list[str] = []
        self.point = "none"
        self.copies = 0
        self.sample_only = self._sample_only()
        self.saved: list[tuple[Any, str, Any]] = []
        # The cuts are made by the machine, at chosen points, not by losing the page cache:
        # fsync, slow on some disks, has nothing to add here.
        self._patch(os, "fsync", lambda descriptor: None)
        self._patch(orchestrator, "locked", _unlocked)
        self._patch(pedidos, "publish", self._publish(pedidos.publish))
        self._patch(pedidos, "set_state", self._set_state(pedidos.set_state))
        self._patch(orchestrator, "clean", self._clean(orchestrator.clean))
        self._patch(inputs, "private_copy", self._private_copy(inputs.private_copy))

    def _patch(self, owner: Any, name: str, value: Any) -> None:
        self.saved.append((owner, name, getattr(owner, name)))
        setattr(owner, name, value)

    def _sample_only(self) -> int:
        """Free bytes with room for a sample of the default request, not for all of it."""
        server = self.world.server
        sizes = orchestrator._parquet_sizes(server, json.loads(self.world.manifests[HOT]))
        names = (HOT, GLOBALS, "dia-2026-11-21", "dia-2026-11-22")
        dumps = sum(len(self.world.plain[n]) for n in names)
        found = orchestrator.estimate(dumps, sizes, [GENERATIONS[d] for d in GENERATED[:-1]])
        return server.margin + found.preparacion + found.muestra

    # -- the points where the server stops ----------------------------------------------------
    def _cut(self, point: str) -> None:
        if self.point == point:
            self.point = "none"
            raise Cut

    def _publish(self, original: Callable[..., None]) -> Callable[..., None]:
        def publish(paths: pedidos.Paths, request_id: str) -> None:
            self._cut("publishing")
            left = self._plain_left(request_id)
            if left:
                self.violations.append(f"R4: {request_id} published with {left} still there")
            original(paths, request_id)

        return publish

    def _set_state(self, original: Callable[..., Any]) -> Callable[..., Any]:
        def set_state(paths: pedidos.Paths, request_id: str, estado: str, **extra: Any) -> Any:
            if estado in pedidos.TERMINAL and extra.get("confirmado"):
                self._cut("confirming")  # the result is written, its state is not
            return original(paths, request_id, estado, **extra)

        return set_state

    def _clean(self, original: Callable[..., None]) -> Callable[..., None]:
        def clean(server: orchestrator.Server, request_id: str) -> None:
            self._cut("cleaning")
            original(server, request_id)

        return clean

    def _private_copy(self, original: Callable[..., str]) -> Callable[..., str]:
        def private_copy(*arguments: Any, **keywords: Any) -> str:
            self.copies += 1
            if self.copies % 3 == 0:
                self._cut("preparing")
            return original(*arguments, **keywords)

        return private_copy

    # -- what is on the disk ------------------------------------------------------------------
    def _plain_left(self, request_id: str) -> list[str]:
        paths = self.world.server.paths
        left = [p.name for p in (paths.taken / request_id, paths.inputs / request_id) if p.exists()]
        return left + [p.name for p in paths.isolated.iterdir()]

    def _states(self) -> dict[str, dict[str, Any]]:
        paths = self.world.server.paths
        return {
            p.stem: json.loads(p.read_text(encoding="utf-8")) for p in paths.states.glob("*.json")
        }

    def _readers_see_only_final(self) -> None:
        """R3 for every reader (E4C4-13), also right after a cut: what is offered in
        ``resultados/`` (E4c-4b, the check of the rehearsal) or published for the PC belongs
        to a terminal, confirmed state with that same result, and once seen never changes."""
        paths = self.world.server.paths
        states = self._states()
        for folder, seen in ((paths.results, self.offered), (paths.published, self.seen)):
            for path in folder.glob("*.json"):
                estado = json.loads(path.read_text(encoding="utf-8"))["estado"]
                state = states.get(path.stem, {})
                assert state.get("estado") == estado and state.get("confirmado"), (
                    f"R3: {path.stem} is seen as {estado} with the state {state.get('estado')}"
                )
                assert seen.setdefault(path.stem, estado) == estado, f"R3: {path.stem} changed"

    def _quiet(self) -> None:
        """Nothing runs: R3, R4 and R2 over everything on the disk."""
        self._readers_see_only_final()
        paths = self.world.server.paths
        for request_id, state in self._states().items():
            assert state["estado"] in pedidos.TERMINAL, f"R3: {request_id} is {state['estado']}"
            if state.get("tipo") == "integral":
                published = paths.published / f"{request_id}.json"
                assert published.exists(), f"R3: {request_id} ended and was never published"
                result = json.loads(published.read_text(encoding="utf-8"))
                assert result["estado"] == state["estado"], f"R3: {request_id} published otherwise"
            if state["estado"] == "completa":
                assert request_id in self.runner.completed, f"R2: {request_id} not complete"
        for directory in (
            paths.taken,
            paths.inputs,
            paths.isolated,
            self.world.server.keys,
            self.world.server.rehearsal,
        ):
            assert not list(directory.iterdir()), f"R4: {directory.name} is not empty"

    # -- rules ----------------------------------------------------------------------------------
    @rule(variant=st.sampled_from(VARIANTS))
    def publish_request(self, variant: str) -> None:
        if variant == "repeated":  # an identifier whose request already ended
            ended = sorted(r for r in self.terminal if r in self.kinds)
            if not ended:
                return
            request_id = ended[-1]
        else:
            self.counter += 1
            request_id = f"20261204T{self.counter:06d}Z-{self.counter:08x}"
        uploads = self.world.server.paths.uploads
        if (uploads / request_id).exists() or (uploads / f"{request_id}.parcial").exists():
            return
        if variant in ("good", "repeated"):
            self.world.upload(request_id)
        elif variant == "changed hot":
            self.world.upload(request_id, changed=HOT)
        elif variant == "changed day":
            self.world.upload(request_id, changed="dia-2026-11-22")
        elif variant == "unpinned day":
            self.world.upload(request_id, days=("2026-11-22", "2026-11-23"))
        elif variant == "extra file":
            self.world.upload(request_id, extra="otro.volcado")
        else:
            self.world.upload(request_id, publish=False)
        self.kinds.setdefault(request_id, variant)

    @rule(
        point=st.sampled_from(POINTS),
        space=st.sampled_from(("plenty", "sample only", "full")),
        honest=st.booleans(),
    )
    def serve(self, point: str, space: str, honest: bool) -> None:
        before = set(self._states())
        world = self.world
        world.fills = space == "full"
        world.free_bytes = self.sample_only if space == "sample only" else 10**13
        self.runner.claim = None if honest else "completa"
        self.point = point
        if point in ("before the result", "after the result"):
            self.runner.cut = point
        try:
            orchestrator.serve(world.server, self.runner)
            cut = False
        except Cut:
            cut = True
        finally:
            world.fills = False
            world.free_bytes = 10**13
            self.runner.cut = None
            self.runner.claim = None
            self.point = "none"
        if cut:
            self._readers_see_only_final()  # what a reader could see while the server was down
            orchestrator.recover(world.server, self.runner)  # the next boot
        self._quiet()
        if cut:
            return
        for request_id in set(self._states()) - before:
            kind = self.kinds[request_id]
            estado = self._states()[request_id]["estado"]
            if kind in REFUSED:
                expected = "rechazada"
            elif space == "full":
                expected = "fallida"
            elif space == "sample only":
                expected = "parcial" if honest else "fallida"
            else:
                expected = "completa"
            assert estado == expected, f"{request_id} ({kind}, {space}): {estado}"

    @rule(point=st.sampled_from(POINTS[:-1]), full=st.booleans())
    def rehearse(self, point: str, full: bool) -> None:
        world = self.world
        world.fills = full
        self.point = point
        if point in ("before the result", "after the result"):
            self.runner.cut = point
        try:
            result = orchestrator.rehearse(world.server, self.runner)
        except Cut:
            result = None
            self._readers_see_only_final()
            orchestrator.recover(world.server, self.runner)
        finally:
            world.fills = False
            self.runner.cut = None
            self.point = "none"
        self._quiet()
        if result is not None:
            assert result["estado"] == ("fallida" if full else "parcial"), result.get("error")

    @rule()
    def hourly_cleaning(self) -> None:
        orchestrator.clean_up(self.world.server, self.runner)
        self._quiet()

    # -- invariants -----------------------------------------------------------------------------
    @invariant()
    def no_rule_broken_inside_a_run(self) -> None:
        assert self.runner.violations == [], self.runner.violations
        assert self.violations == [], self.violations

    @invariant()
    def a_terminal_state_never_changes(self) -> None:
        """Its state and its history: only the flags confirmado and publicado follow."""
        for request_id, state in self._states().items():
            now = (state["estado"], state["historia"])
            if request_id in self.terminal:
                assert now == self.terminal[request_id], f"R3: {request_id} changed: {now}"
            elif state["estado"] in pedidos.TERMINAL:
                self.terminal[request_id] = now

    def teardown(self) -> None:
        for owner, name, value in reversed(self.saved):
            setattr(owner, name, value)
        shutil.rmtree(self.root, ignore_errors=True)


TestRestore = Restore.TestCase
TestRestore.settings = settings(
    max_examples=40,
    stateful_step_count=10,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


# -- the mutants ----------------------------------------------------------------------------
def _publish_before_cleaning(monkeypatch: pytest.MonkeyPatch) -> None:
    def conclude(server: Any, request_id: str, result: dict, publish: bool) -> None:
        pedidos.confirm(server.paths, request_id, result)
        if publish:
            pedidos.publish(server.paths, request_id)
        orchestrator.clean(server, request_id)

    monkeypatch.setattr(orchestrator, "conclude", conclude)


def _day_copies_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        inputs,
        "authenticate_day_copy",
        lambda entries, pinned, dump, manifest: json.loads(manifest.read_text(encoding="utf-8")),
    )


def _parquet_read_from_the_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    def copy_parquet(server: Any, manifest: dict, work: Path, guard: Any) -> dict[str, Path]:
        found = {}
        for entry in orchestrator._excluded(manifest):
            directory = orchestrator._generation_dir(server, entry)
            if directory is not None:
                found[entry["generacion"]] = directory
        return found

    monkeypatch.setattr(orchestrator, "_copy_parquet", copy_parquet)


def _a_sample_accepted_as_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    original = orchestrator.verdict
    monkeypatch.setattr(
        orchestrator,
        "verdict",
        lambda request_id, prepared, result, code: (
            result if result is not None else original(request_id, prepared, result, code)
        ),
    )


def _no_floor_during_the_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orchestrator.Guard, "check", lambda self: None)


def _an_identifier_taken_again(monkeypatch: pytest.MonkeyPatch) -> None:
    def take(paths: pedidos.Paths, request_id: str) -> bool:
        pedidos.set_state_flag(paths, request_id, estado="tomado", tipo="integral")
        (paths.uploads / request_id).rename(paths.taken / request_id)
        return True

    monkeypatch.setattr(pedidos, "take", take)


def _offered_before_its_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """The order before E4C4-13: the result in resultados/ before its terminal state."""

    def confirm(paths: pedidos.Paths, request_id: str, result: dict) -> None:
        pedidos.write_durably(paths.results / f"{request_id}.json", result)
        pedidos.write_durably(paths.private_result(request_id), result)
        pedidos.set_state(paths, request_id, result["estado"], confirmado=True)
        pedidos.offer(paths, request_id)

    monkeypatch.setattr(pedidos, "confirm", confirm)


def _a_cut_left_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    original = pedidos.sanitize
    monkeypatch.setattr(
        pedidos, "sanitize", lambda paths, running, now=None: original(paths, True, now)
    )


Step = tuple[str, dict[str, Any]]
GOOD: Step = ("publish_request", {"variant": "good"})


def _serve(point: str = "none", space: str = "plenty", honest: bool = True) -> Step:
    return ("serve", {"point": point, "space": space, "honest": honest})


# Each mutant with the fixed trace of the machine that exposes it: the same rules and the same
# invariants as the search, without waiting for the search to draw that trace.
MUTANTS: dict[str, tuple[Callable[[pytest.MonkeyPatch], None], list[Step]]] = {
    "R4: publish before cleaning": (_publish_before_cleaning, [GOOD, _serve()]),
    "R1: day copies not authenticated": (
        _day_copies_not_authenticated,
        [("publish_request", {"variant": "changed day"}), _serve()],
    ),
    "R1: the Parquet read where kbot_archive writes it": (
        _parquet_read_from_the_archive,
        [GOOD, _serve()],
    ),
    "R2: a sample accepted as complete": (
        _a_sample_accepted_as_complete,
        [GOOD, _serve(space="sample only", honest=False)],
    ),
    "R5: no floor during the preparation": (
        _no_floor_during_the_preparation,
        [GOOD, _serve(space="full")],
    ),
    "R3/R6: an identifier taken again": (
        _an_identifier_taken_again,
        [GOOD, _serve(), ("publish_request", {"variant": "repeated"}), _serve()],
    ),
    "R3: a cut left as it is": (_a_cut_left_as_it_is, [GOOD, _serve("before the result")]),
    "R3: a result offered before its state (E4C4-13)": (
        _offered_before_its_state,
        [GOOD, _serve("confirming")],
    ),
}


def _run(trace: list[Step]) -> None:
    machine = Restore()
    try:
        for name, arguments in trace:
            getattr(machine, name)(**arguments)
            machine.no_rule_broken_inside_a_run()
            machine.a_terminal_state_never_changes()
    finally:
        machine.teardown()


@pytest.mark.parametrize("mutant", sorted(MUTANTS))
def test_the_trace_of_each_mutant_passes_without_it(mutant: str) -> None:
    _run(MUTANTS[mutant][1])


@pytest.mark.parametrize("mutant", sorted(MUTANTS))
def test_the_machine_catches_the_mutant(mutant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    apply, trace = MUTANTS[mutant]
    apply(monkeypatch)
    with pytest.raises(AssertionError):
        _run(trace)
