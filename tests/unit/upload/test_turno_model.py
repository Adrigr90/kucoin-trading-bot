"""The fault model of the bucket that two installations share (02 §7.11.5, KI4), with
Hypothesis: random sequences of copies, prunings, cycles of each one, deaths and answers lost in
the middle of a ``PUT``, and objects that land much later, also between the listing of the other
one and its uploads.

The random sequences rarely reach some orders, so two fixed traces of the same machine go with
them: an object of the other one in the air when there is room for only one, and one of its own.

The rules, at every ``PUT`` of Kraken's:

* **T1, one in the air:** nothing of its own is in the air under another name;
* **T2, noted:** its state on the disk names the object, and its bytes are not fewer;
* **T3, the admission:** what the bucket holds, all that KuCoin has in the air and the object
  fit in the budget. The declared supposition: what is in the air of copies that left KuCoin's
  disk is not over the fixed amount;

and after every step:

* **T4, the note stays:** what Kraken has in the air is what its state names;
* **T5, what it adds:** at most one object of the limit;

and at the end, without faults (**T6**): nothing is noted, and its newest copy is in the bucket
if it fits.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from kbot.backup import local
from kbot.core.instancia import INSTANCES
from kbot.upload import nombres, service, turno
from kbot.upload import state as upload_state
from kbot.upload.budget import RequestBudget
from kbot.upload.store import CountedStore, Transient
from tests.unit.upload.support import hot_name, publish
from tests.unit.upload.test_turno import Killed, Two

BUDGET, LIMIT, FIXED = 30_000, 3_000, 2_000
SMALL = {(service, "BUDGET_BYTES"): BUDGET, (turno, "OBJECT_LIMIT"): LIMIT, (turno, "GONE"): FIXED}
SIZES = st.integers(1, LIMIT - 700)
OTHERS = "caliente/otra/volcado.age"
ENDINGS = st.sampled_from([None, None, Killed(), Transient("lost")])


class Shared(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.before = {(m, a): getattr(m, a) for m, a in [*SMALL, (nombres, "INSTANCE")]}
        for (module, name), value in SMALL.items():
            setattr(module, name, value)
        self.root = Path(tempfile.mkdtemp())
        self.two = Two(self.root)
        self.put = self.two.storage.put_new
        self.two.storage.put_new = self._put  # type: ignore[method-assign]
        self.listing = self.two.storage.list_versions
        self.two.storage.list_versions = self._list  # type: ignore[assignment,method-assign]
        self.sender, self.broken = "kucoin", False
        self.fails: tuple[int, BaseException] | None = None
        self.lands_after_listing = False

    def teardown(self) -> None:
        try:
            if not self.broken:  # its own failure says more than the one of the end
                self._end()
        finally:
            for (module, name), value in self.before.items():
                setattr(module, name, value)
            shutil.rmtree(self.root, ignore_errors=True)

    # -- the bucket ---------------------------------------------------------------------
    def _air(self, whose: str) -> dict[str, int]:
        """What may still appear: a name in use is never taken again."""
        found: dict[str, int] = {}
        for name, data in self.two.storage.limbo:
            theirs = name.startswith("kraken/") == (whose == "kraken")
            if theirs and self.two.storage._current(name) is None:
                found[name] = max(found.get(name, 0), len(data))
        return found

    def _gone(self) -> tuple[int, int]:
        """What KuCoin has in the air of copies that left its disk, and the fixed amount."""
        disk = self.two.other.data / "backups"
        gone = sum(
            b for n, b in self._air("kucoin").items() if not (disk / n.split("/")[1]).exists()
        )
        hot = [
            sum((p / f).stat().st_size for f in (local.DUMP, local.MANIFEST))
            for p in disk.glob("caliente-*")
        ]
        return gone, max(FIXED, 2 * max(hot, default=0))

    def _put(self, namespace: str, name: str, path: Path) -> None:
        size = path.stat().st_size
        if self.sender == "kraken":
            others = self._air("kraken").keys() - {name}
            assert not others, f"T1: {others} in the air"
            note = self.two.state.get("en_el_aire")
            assert isinstance(note, dict), "T2: nothing is noted"
            assert note["objeto"] == name and note["bytes"] >= size, f"T2: {note}"
            gone, fixed = self._gone()
            if gone <= fixed:
                total = self.two.storage.used + sum(self._air("kucoin").values()) + size
                assert total <= BUDGET, f"T3: {total}"
        if self.fails is not None and self.fails[0] == 0:
            self.two.storage.late[name] = self.fails[1]
        elif self.fails is not None:
            self.fails = (self.fails[0] - 1, self.fails[1])
        self.put(namespace, name, path)

    def _list(self, namespace: str, page: str | None) -> object:
        found = self.listing(namespace, page)
        if self.lands_after_listing:
            self.two.storage.land()
        return found

    # -- the steps ----------------------------------------------------------------------
    def _prunes(self, keep: int) -> None:
        for data in (self.two.other.data, self.two.here.data):
            for path in sorted((data / "backups").glob("caliente-*"))[:-keep]:
                shutil.rmtree(path)

    @rule(
        who=st.sampled_from(["kucoin", "kraken"]),
        size=st.none() | SIZES,
        keep=st.integers(1, 3),
        room=st.none() | st.integers(0, BUDGET),
        nth=st.integers(0, 1),
        ending=ENDINGS,
        lands=st.booleans(),
    )
    def cycle(
        self,
        who: str,
        size: int | None,
        keep: int,
        room: int | None,
        nth: int,
        ending: BaseException | None,
        lands: bool,
    ) -> None:
        """One of them makes a copy, or not, and uploads."""
        self.two.clock.advance(minutes=1)
        if size is not None:
            directory = (self.two.other if who == "kucoin" else self.two.here).data / "backups"
            publish(directory, hot_name(self.two.clock.now), b"x" * size)
        self._prunes(keep)
        if room is not None:
            self._leaves(room)
        self.sender, self.lands_after_listing = who, lands
        self.fails = None if ending is None else (nth, ending)
        nombres.INSTANCE = INSTANCES[who]  # type: ignore[misc]
        self.broken = True
        try:
            self._run(who)
            self.broken = False
        except Killed:
            self.broken = False
        finally:
            self.two.storage.late.clear()
            self.fails, self.lands_after_listing = None, False

    def _leaves(self, room: int) -> None:
        """Another object of KuCoin's leaves this much of the budget, and the old versions that
        the lifecycle of the bucket removes are not there any more."""
        objects = self.two.storage.objects
        for name in [n for n in objects if self.two.storage._current(n) is None]:
            del objects[name]
        objects.pop(OTHERS, None)
        if (used := BUDGET - room - self.two.storage.used) > 0:
            self.two.storage._add(OTHERS, b"z" * used)

    def _run(self, who: str) -> service.Report:
        if who == "kraken":
            self.two.clock.now = self.two.clock.now.replace(minute=5) + timedelta(hours=1)
            return self.two.run(hot_every_hours=1)
        directory = self.two.other.data / "subidas"
        budget = RequestBudget(directory / upload_state.COUNTER, clock=self.two.clock)
        return service.Uploader(
            CountedStore(self.two.storage, budget),
            deletions=self.two.deletions,
            backups=self.two.other.data / "backups",
            globals_dir=self.two.other.data / "backups" / "globales",
            directory=directory,
            clock=self.two.clock,
            hot_every_hours=1,
        ).run()

    @rule()
    def lands(self) -> None:
        self.two.storage.land()

    # -- the rules ----------------------------------------------------------------------
    @invariant()
    def what_is_in_the_air_is_noted(self) -> None:
        air = self._air("kraken")
        if not air:
            return
        note = self.two.state.get("en_el_aire")
        assert isinstance(note, dict) and air.keys() == {note["objeto"]}, f"T4: {air}, {note}"
        assert sum(air.values()) <= min(LIMIT, note["bytes"]), f"T5: {air}"

    def _end(self) -> None:
        nombres.INSTANCE = INSTANCES["kraken"]  # type: ignore[misc]
        self.sender = "kraken"
        self.two.storage.land()
        report = self._run("kraken")
        assert self.two.state.get("en_el_aire") is None, f"T6: {report}"
        newest = [p.name for p in sorted((self.two.here.data / "backups").glob("caliente-*"))][-1:]
        if newest and not report.errors:
            assert newest[0] in self.two.state["verificadas"], f"T6: {newest}"  # type: ignore[operator]


TestShared = Shared.TestCase
TestShared.settings = settings(
    max_examples=int(os.environ.get("KBOT_MODEL_EXAMPLES", "60")),
    stateful_step_count=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    report_multiple_bugs=False,
)


@pytest.mark.parametrize(
    ("first", "ending", "room"),
    [
        ("kucoin", Killed(), 3_500),  # there is room for ours, and not for the two
        ("kucoin", Transient("lost"), 3_500),
        ("kraken", Killed(), BUDGET),  # the next one waits for what is in the air
        ("kraken", Transient("lost"), BUDGET),
    ],
    ids=str,
)
@pytest.mark.parametrize("lands", [True, False])
def test_the_orders_that_the_random_sequences_rarely_reach(
    first: str, ending: BaseException, room: int, lands: bool
) -> None:
    machine = Shared()
    try:
        machine.cycle(first, 2_000, 3, BUDGET, 0, ending, False)
        machine.what_is_in_the_air_is_noted()
        machine.cycle("kraken", 2_000, 3, room, 0, None, lands)
        machine.what_is_in_the_air_is_noted()
    finally:
        machine.teardown()
