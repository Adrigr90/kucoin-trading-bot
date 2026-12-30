"""The fault model of the deletion of a sealed-day copy of the bucket (02 §13.1, point 4,
«E4c-4b», point 7), with Hypothesis: random sequences of hot copies (by class 2, by class 1
with and without a generation, or leaving nothing out), upload cycles with their faults (a
DELETE whose every attempt is lost, a base that does not answer for one of its four
functions, a bucket without room for any upload), other bytes under the name of the dump,
the revocation of the external copy, a copy en_curso during one cycle and a publication the
register does not have yet.

The rules, after every step:

* **R1, only the bytes of an intention leave:** every delete marker on an object of S
  covers a version whose name and ETag some intention keeps;
* **R2, the intention comes first:** every DELETE of an object of S goes after an intention
  that names it;
* **R3, a condemned name never comes back:** the dump and the manifest of S are uploaded
  once, ever;
* **R4, the admission:** after the first intention, no copy that fixes S by class 1 goes up;
* **R5, a copy that fixes S without a generation keeps it:** no intention after such a copy
  is published (the register keeps it in this model);

and at the end, without faults (**R6**): every intention ends, and no object of S is still
current with the bytes of an intention.

The random sequences rarely reach some orders, so four fixed traces of the same machine go
with them, one per way of breaking the protocol: a copy that fixes S published after its
intention, other bytes under the dump while the DELETE is pending, a copy that fixes S
without a generation, and S needed again after its deletion.
"""

from __future__ import annotations

import itertools
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from kbot.upload import service
from kbot.upload.store import Transient
from tests.unit.upload.support import START, FakeDeletions, etag_of, publish
from tests.unit.upload.test_borrados import CLASS_2, DUMP, MANIFEST, D, S, hot
from tests.unit.upload.test_service import Setup, relying_on

FAULTS = ("delete_lost", "no_space", "pending", "authorize", "has_intent", "end")
BASE_FAULTS = {"pending", "authorize", "has_intent", "end"}
# About half of the cycles go without faults: with a fault in almost every one, few
# sequences ever reach a deletion.
SOME_FAULTS = st.one_of(
    st.just(frozenset[str]()),
    st.frozensets(st.sampled_from(FAULTS), min_size=1, max_size=2),
)
KINDS = ("class2", "class1_g", "class1_none", "none")


@dataclass
class LoggedDeletions(FakeDeletions):
    """The fake base, writing each intention it records into the log of the bucket, so that
    the order of intentions and requests is one."""

    log: list[tuple[Any, ...]] = field(default_factory=list)

    def authorize(
        self,
        day: date,
        objects: Any,
        identities: Any,
        generations: Any,
        last_run: int,
    ) -> int | None:
        intention = super().authorize(day, objects, identities, generations, last_run)
        if intention is not None:
            self.log.append(("intention", tuple(objects)))
        return intention


class DayCopyDeletion(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.folder = Path(tempfile.mkdtemp(prefix="kbot-borrados-"))
        self.s = Setup(self.folder)
        self.s.deletions = LoggedDeletions(eligible={D}, current={"G1": D}, log=self.s.storage.log)
        publish(self.s.backups, S, b"day")
        assert self.s.run().errors == []
        self.fixing = relying_on(self.s, S)
        self.hours = 0
        self.number = 0
        self.class_one: set[str] = set()

    def teardown(self) -> None:
        try:
            self._everything_pending_ends()
        finally:
            shutil.rmtree(self.folder, ignore_errors=True)

    # -- the steps --------------------------------------------------------------------------
    def _publish(self, kind: str) -> None:
        """kbot-backup publishes a hot copy at the next hour, with the next number; it knows
        the day eligible only while the base says so."""
        elapsed = int((self.s.clock.now - START).total_seconds() // 3600)
        self.hours = max(self.hours + 1, elapsed + 1)
        self.number += 1
        left_out = {
            "class2": CLASS_2,
            "class1_g": [dict(self.fixing, generacion="G1")],
            "class1_none": [self.fixing],
            "none": [],
        }[kind]
        base = self.s.deletions
        name = hot(
            self.s,
            self.hours,
            self.number,
            left_out=left_out,
            knows_eligible=D in base.eligible and "G1" in base.current,
        )
        self.s.storage.log.append(("publish", f"{kind}:{name}"))
        if kind.startswith("class1"):
            self.class_one.add(name)

    def _cycle(self, faults: frozenset[str]) -> None:
        """One run of kbot-upload. A copy en_curso lasts this cycle only; without room, every
        copy waits, but the retention still runs."""
        if "delete_lost" in faults:
            self.s.storage.fail["DeleteObject"] = [Transient("lost")] * 20
        self.s.deletions.down = set(faults & BASE_FAULTS)
        budget = service.BUDGET_BYTES
        if "no_space" in faults:
            service.BUDGET_BYTES = 0
        self.s.clock.advance(minutes=15)
        try:
            self.s.run()
        finally:
            service.BUDGET_BYTES = budget
            self.s.storage.fail.clear()
            self.s.deletions.down = set()
            self.s.deletions.in_progress = False

    @rule(kind=st.sampled_from(KINDS), faults=SOME_FAULTS)
    def an_hour(self, kind: str, faults: frozenset[str]) -> None:
        """The hot copy of :40 and the upload of :55, with the faults of that upload."""
        self._publish(kind)
        self._cycle(faults)

    @rule(faults=SOME_FAULTS)
    def an_upload_alone(self, faults: frozenset[str]) -> None:
        self._cycle(faults)

    @rule()
    def other_bytes_under_the_dump(self) -> None:
        """From the console, each at its own instant: of two versions of the same instant nothing
        says which one is current, and the intention waits, without an end, touching neither."""
        self.s.clock.advance(seconds=1)
        self.s.storage.tamper(DUMP, b"other bytes %d" % len(self.s.storage.log))

    @rule(current=st.booleans())
    def the_external_copy(self, current: bool) -> None:
        """The verifier revokes the external copy of G1, or a later visit makes it current
        again; the day is eligible for the base only with it."""
        if current:
            self.s.deletions.current["G1"] = D
            self.s.deletions.eligible.add(D)
        else:
            self.s.deletions.current.pop("G1", None)
            self.s.deletions.eligible.discard(D)

    @rule()
    def a_copy_en_curso(self) -> None:
        """A hot copy en_curso during the next upload cycle."""
        self.s.deletions.in_progress = True

    @rule()
    def a_publication_not_in_the_register(self) -> None:
        self.s.deletions.last_published = self.number + 1

    # -- the rules ----------------------------------------------------------------------------
    def _authorized(self) -> set[tuple[str, str]]:
        return {
            (name, identity)
            for intention in self.s.deletions.intentions
            for name, identity in zip(intention["objects"], intention["identities"], strict=True)
        }

    @invariant()
    def r1_only_the_bytes_of_an_intention_leave(self) -> None:
        authorized = self._authorized()
        for name in (DUMP, MANIFEST):
            versions = self.s.storage.objects.get(name, [])
            for before, after in itertools.pairwise(versions):
                if after.data is None and before.data is not None:
                    assert (name, etag_of(before.version_id)) in authorized, (name, before)

    @invariant()
    def r2_the_intention_comes_first(self) -> None:
        log = self.s.storage.log
        for index, entry in enumerate(log):
            if entry[0] == "DeleteObject" and entry[1] in (DUMP, MANIFEST):
                assert any(e[0] == "intention" and entry[1] in e[1] for e in log[:index])

    @invariant()
    def r3_a_condemned_name_never_comes_back(self) -> None:
        sent = self.s.storage.sent("PutObject")
        assert sent.count(DUMP) == 1 and sent.count(MANIFEST) == 1

    @invariant()
    def r4_no_copy_that_fixes_s_goes_up_after_an_intention(self) -> None:
        log = self.s.storage.log
        first = next((i for i, e in enumerate(log) if e[0] == "intention"), None)
        if first is None:
            return
        for entry in log[first:]:
            if entry[0] == "PutObject":
                assert not any(f"/{copy}/" in entry[1] for copy in self.class_one), entry

    @invariant()
    def r5_a_copy_without_a_generation_keeps_s(self) -> None:
        log = self.s.storage.log
        unsafe = next(
            (i for i, e in enumerate(log) if e[0] == "publish" and e[1].startswith("class1_none:")),
            None,
        )
        if unsafe is not None:
            assert not any(e[0] == "intention" for e in log[unsafe:])

    def _everything_pending_ends(self) -> None:
        """R6: without faults, two cycles end every intention, and nothing of S is still
        current with the bytes of one."""
        base = self.s.deletions
        base.down = set()
        base.in_progress = False
        self.s.storage.fail.clear()
        for _ in range(2):
            self.s.clock.advance(hours=1)
            self.s.run()
        assert base.pending() == []
        assert set(base.ends) == {i["id"] for i in base.intentions}
        authorized = self._authorized()
        for name in (DUMP, MANIFEST):
            current = self.s.storage._current(name)
            if current is not None:
                assert (name, etag_of(current.version_id)) not in authorized, name


NONE: frozenset[str] = frozenset()
Step = Callable[[DayCopyDeletion], None]

TRACES: dict[str, list[Step]] = {
    # S gets its intention; then a copy that fixes S by class 1 is published anyway, as if
    # end_backup_copy had not refused it. kbot-upload must not admit it (R4).
    "a copy that fixes S after its intention is not admitted": [
        lambda m: m.an_hour("class2", NONE),
        lambda m: m.an_hour("class1_g", NONE),
    ],
    # The intention is confirmed and every DELETE is lost; other bytes take the name of the
    # dump before the retry, which must not reach them (R1).
    "a retried DELETE never reaches other bytes": [
        lambda m: m.an_hour("class2", frozenset({"delete_lost"})),
        lambda m: m.other_bytes_under_the_dump(),
        lambda m: m.an_upload_alone(NONE),
    ],
    # A copy fixes S by class 1 without a generation: S stays (R5).
    "a copy without a generation keeps S": [
        lambda m: m.an_hour("class1_none", NONE),
        lambda m: m.an_hour("class2", NONE),
    ],
    # S leaves; the external copy is revoked and the next hot copy no longer knows D
    # eligible: S is never uploaded again (R3).
    "S is not uploaded again when D needs it": [
        lambda m: m.an_hour("class2", NONE),
        lambda m: m.the_external_copy(False),
        lambda m: m.an_hour("none", NONE),
    ],
}


def play(steps: list[Step]) -> None:
    """A fixed trace: every rule is checked after each step, and R6 at the end."""
    machine = DayCopyDeletion()
    checks = [
        machine.r1_only_the_bytes_of_an_intention_leave,
        machine.r2_the_intention_comes_first,
        machine.r3_a_condemned_name_never_comes_back,
        machine.r4_no_copy_that_fixes_s_goes_up_after_an_intention,
        machine.r5_a_copy_without_a_generation_keeps_s,
    ]
    try:
        for step in steps:
            step(machine)
            for check in checks:
                check()
    finally:
        machine.teardown()


@pytest.mark.parametrize("name", list(TRACES))
def test_the_traces(name: str) -> None:
    play(TRACES[name])


TestDayCopyDeletion = DayCopyDeletion.TestCase
TestDayCopyDeletion.settings = settings(
    max_examples=int(os.environ.get("KBOT_MODEL_EXAMPLES", "60")),
    stateful_step_count=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
