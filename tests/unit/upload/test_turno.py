"""The turn of an upload that shares the bucket with another installation (02 §7.11.5, KI4):
its part of the hour, the lock, what each one may have in the air, and who says that the bucket
is over its 19 GB. The two real processes are in ``test_turno_linux``."""

from __future__ import annotations

import dataclasses
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbot.backup import local
from kbot.core.instancia import INSTANCES, Instance
from kbot.upload import nombres, service, turno, vigila
from kbot.upload import state as upload_state
from kbot.upload.budget import RequestBudget
from kbot.upload.store import CountedStore, Transient
from tests.unit.upload.support import Clock, FakeDeletions, FakeObjectStorage, counter, publish

HOUR = datetime(2026, 12, 28, 6, tzinfo=UTC)
LONG_AGO = 86_400.0
GB = 10**9
HOT = "caliente-20261228T001000Z"
NEXT = "caliente-20261228T061000Z"


# the part of the hour and the lock ----------------------------------------------------------


class Kernel:
    """What ``turn`` asks the system: the lock, free from a moment on, and the alarm."""

    def __init__(self, tmp_path: Path, now: datetime, free_at: datetime | None = None) -> None:
        self.lock = tmp_path / ".lock"
        self.lock.write_bytes(b"")
        self.clock = Clock(now)
        self.free_at = now if free_at is None else free_at
        self.alarms: list[float] = []
        self.tries = 0

    def take(self, descriptor: int) -> bool:
        os.fstat(descriptor)  # it is open
        self.tries += 1
        return self.clock.now >= self.free_at

    def turn(self, boot: float = LONG_AGO) -> turno.Turn:
        """What it gets, with its lock already back."""
        with turno.turn(
            self.lock,
            clock=self.clock,
            sleep=lambda s: self.clock.advance(seconds=s),
            since_boot=lambda: boot,
            take=self.take,
            alarm=self.alarms.append,
        ) as got:
            return got


def at(minute: float) -> datetime:
    return HOUR + timedelta(minutes=minute)


@pytest.mark.parametrize("minute", range(60))
def test_only_the_first_45_minutes_take_the_lock(tmp_path: Path, minute: int) -> None:
    kernel = Kernel(tmp_path, at(minute))
    if minute < 45:
        assert kernel.turn().hour == HOUR
        assert kernel.alarms == [60.0 * (50 - minute)]
    else:
        with pytest.raises(turno.Deferred, match=f"the minute {minute} is out"):
            kernel.turn()
        assert kernel.tries == 0 and kernel.alarms == []


@pytest.mark.parametrize(
    ("free", "gets"), [(26, True), (44, True), (44.98, True), (45, False), (59, False), (90, False)]
)
def test_it_waits_for_the_other_one_until_the_45(tmp_path: Path, free: float, gets: bool) -> None:
    kernel = Kernel(tmp_path, at(25), at(free))
    if gets:
        kernel.turn()
        left = (at(50) - kernel.clock.now).total_seconds()
        assert kernel.alarms == [left] and 300 < left <= 24 * 60
    else:
        with pytest.raises(turno.Deferred):
            kernel.turn()
        assert kernel.clock.now == at(45) and kernel.alarms == []


@pytest.mark.parametrize(
    ("to", "alarms"),
    [
        (at(46), [240.0]),  # it still ends by itself
        (at(52), []),
        (at(-30), [1200.0]),
        (at(60 + 3), [47 * 60.0]),  # another hour, that is not the one it waited for
    ],
)
def test_the_hour_is_looked_at_again_with_the_lock(
    tmp_path: Path, to: datetime, alarms: list[float]
) -> None:
    kernel = Kernel(tmp_path, at(25))
    take = kernel.take

    def jump(descriptor: int) -> bool:
        kernel.clock.now = to
        kernel.free_at = to
        return take(descriptor)

    kernel.take = jump  # type: ignore[method-assign]
    with pytest.raises(turno.Deferred):
        kernel.turn()
    assert kernel.alarms == alarms


@pytest.mark.parametrize(("boot", "gets"), [(0.0, False), (899.0, False), (900.0, True)])
def test_after_a_boot_the_other_one_goes_first(tmp_path: Path, boot: float, gets: bool) -> None:
    kernel = Kernel(tmp_path, at(5))
    if gets:
        kernel.turn(boot)
    else:
        with pytest.raises(turno.Deferred, match="started"):
            kernel.turn(boot)
        assert kernel.tries == 0


def test_a_lock_that_is_not_there_is_an_error_and_is_not_made(tmp_path: Path) -> None:
    kernel = Kernel(tmp_path, at(5))
    kernel.lock.unlink()
    with pytest.raises(FileNotFoundError):
        kernel.turn()
    assert list(tmp_path.iterdir()) == []


def test_the_lock_is_opened_to_read_inherited_by_nobody_and_always_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[int, int]] = []
    real = os.open

    def spy(path: Path, flags: int, *more: int) -> int:
        descriptor = real(path, flags, *more)
        opened.append((descriptor, flags))
        assert not os.get_inheritable(descriptor)
        return descriptor

    monkeypatch.setattr(turno.os, "open", spy)
    Kernel(tmp_path, at(5)).turn()
    with pytest.raises(turno.Deferred):
        Kernel(tmp_path, at(44), at(60)).turn()
    assert [flags for _, flags in opened] == [os.O_RDONLY] * 2
    for descriptor, _ in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)


# the cycle inside the turn ------------------------------------------------------------------

BUDGET, LIMIT, FIXED = 40_000, 3_000, 2_000


@pytest.fixture
def kraken(monkeypatch: pytest.MonkeyPatch) -> Instance:
    """This process is of Kraken's installation, with a small bucket."""
    here = INSTANCES["kraken"]
    monkeypatch.setattr(nombres, "INSTANCE", here)
    monkeypatch.setattr(service, "BUDGET_BYTES", BUDGET)
    monkeypatch.setattr(turno, "OBJECT_LIMIT", LIMIT)
    monkeypatch.setattr(turno, "GONE", FIXED)
    return here


class Two:
    """The disks of the two installations and their bucket."""

    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock(at(25))
        self.storage = FakeObjectStorage(clock=self.clock)
        self.deletions = FakeDeletions()
        self.other = dataclasses.replace(INSTANCES["kucoin"], data=tmp_path / "kucoin")
        self.here = dataclasses.replace(INSTANCES["kraken"], data=tmp_path / "kraken")
        for data in (self.other.data, self.here.data):
            (data / "backups" / "globales").mkdir(parents=True)
            (data / "subidas").mkdir()
            counter(data / "subidas")
        self.backups = self.here.data / "backups"
        self.uploads = self.here.data / "subidas"

    def run(self, hot_every_hours: int = service.HOT_UPLOAD_HOURS) -> service.Report:
        turn = turno.Turn(self.clock.now.replace(minute=0, second=0), self.clock, self.other)
        budget = RequestBudget(self.uploads / upload_state.COUNTER, clock=self.clock)
        return service.Uploader(
            CountedStore(self.storage, budget, turn.before_put),
            deletions=self.deletions,
            backups=self.backups,
            globals_dir=self.backups / "globales",
            directory=self.uploads,
            clock=self.clock,
            hot_every_hours=hot_every_hours,
            turn=turn,
        ).run()

    def theirs(self, name: str, size: int) -> int:
        """A copy of the other one on its disk; its bytes."""
        directory = self.other.data / "backups"
        if name.startswith(local.GLOBALS_PREFIX):
            directory /= "globales"
        copy = publish(directory, name, b"x" * size)
        return sum((copy.path / f).stat().st_size for f in (local.DUMP, local.MANIFEST))

    def fill(self, used: int) -> None:
        """The bucket holds this, in one object of the other one."""
        self.storage._add("caliente/otra/volcado.age", b"z" * (used - self.storage.used))

    @property
    def state(self) -> dict[str, object]:
        loaded = upload_state.load(self.uploads / upload_state.STATE)
        assert loaded is not None
        return loaded

    def mine(self) -> list[str]:
        return [n for n in self.storage.current_names() if n.startswith("kraken/")]


@pytest.fixture
def two(tmp_path: Path, kraken: Instance) -> Iterator[Two]:
    yield Two(tmp_path)


def test_a_cycle_in_its_turn(two: Two) -> None:
    publish(two.backups, HOT, b"hot")
    report = two.run()
    assert (report.errors, report.uploaded) == ([], [HOT])
    dump, manifest = nombres.objects_of(HOT)
    assert dump == f"kraken/caliente/{HOT}/volcado.age"
    assert two.mine() == sorted((dump, manifest))
    # each one is read again before the next one goes out, and the dump only once
    sent = [e for e in two.storage.log if e[0] in ("PutObject", "GetObject")]
    assert sent == [
        ("PutObject", dump),
        ("GetObject", dump),
        ("PutObject", manifest),
        ("GetObject", manifest),
        ("GetObject", manifest),
    ]
    assert two.state["en_el_aire"] is None and two.state["aplazada"] is None
    assert two.state["ultima_caliente_fuera"] == HOT


def test_each_object_is_noted_durably_before_it_goes_out(
    two: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = publish(two.backups, HOT, b"hot")
    notes = []
    put = two.storage.put_new

    def spy(namespace: str, name: str, path: Path) -> None:
        notes.append((name, two.state.get("en_el_aire")))
        put(namespace, name, path)

    monkeypatch.setattr(two.storage, "put_new", spy)
    two.run()
    volcado = copy.manifest["volcado"]
    expected = zip(
        nombres.objects_of(HOT),
        (volcado["sha256_cifrado"], local.sha256_file(copy.path / local.MANIFEST)),
        (3, (copy.path / local.MANIFEST).stat().st_size),
        strict=True,
    )
    moment = at(25).isoformat()
    assert notes == [
        (n, {"objeto": n, "bytes": size, "huellas": [sha], "anotado": moment})
        for n, sha, size in expected
    ]


# what may still be in the air ---------------------------------------------------------------


class Killed(BaseException):
    """The process ends here: nothing of it runs any more."""


@pytest.mark.parametrize("ending", [Killed(), Transient("the answer was lost")], ids=repr)
@pytest.mark.parametrize("which", [0, 1], ids=["the dump", "the manifest"])
@pytest.mark.parametrize("lands", ["before the next cycle", "after its listing", "never"])
def test_an_upload_without_a_known_end(
    two: Two, ending: BaseException, which: int, lands: str
) -> None:
    """Until its object is read again nothing else goes out, and it is sent with the same name."""
    publish(two.backups, HOT, b"hot")
    name = nombres.objects_of(HOT)[which]
    two.storage.late[name] = ending
    if isinstance(ending, Killed):
        with pytest.raises(Killed):
            two.run()
    else:
        assert "Transient" in two.run().errors[0]
    note = two.state["en_el_aire"]
    assert isinstance(note, dict) and note["objeto"] == name
    two.storage.late.clear()
    publish(two.backups, NEXT, b"newer")
    two.clock.advance(hours=6)
    if lands == "before the next cycle":
        two.storage.land()
    if lands == "after its listing":
        listing = two.storage.list_versions

        def late(namespace: str, page: str | None) -> object:
            found = listing(namespace, page)
            two.storage.land()
            return found

        two.storage.list_versions = late  # type: ignore[assignment,method-assign]
    two.storage.log.clear()
    report = two.run()
    assert report.errors == [] and two.state["en_el_aire"] is None
    first = next(e for e in two.storage.log if e[0] in ("PutObject", "GetObject"))
    assert first == ("GetObject" if lands.startswith("before") else "PutObject", name)
    assert NEXT in report.uploaded
    names = [n for op, n in two.storage.log if op == "PutObject"]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("landed", [False, True])
def test_a_note_whose_copy_is_gone(two: Two, landed: bool) -> None:
    """Nothing lets it go by itself; if its object appears, reading it is enough."""
    copy = publish(two.backups, HOT, b"hot")
    name = nombres.objects_of(HOT)[0]
    two.storage.late[name] = Killed()
    with pytest.raises(Killed):
        two.run()
    two.storage.late.clear()
    for file in copy.path.iterdir():
        file.unlink()
    copy.path.rmdir()
    publish(two.backups, NEXT, b"newer")
    two.clock.advance(hours=6)
    if landed:
        two.storage.land()
    try:
        report = two.run()
    except RuntimeError as error:  # the last guard of the cycle
        raise AssertionError("another object went out") from error
    if landed:
        assert report.uploaded == [NEXT] and two.state["en_el_aire"] is None
    else:
        assert report.uploaded == [] and "its copy is gone" in report.errors[0]
        assert two.mine() == [] and two.state["en_el_aire"]


def test_a_day_copy_made_again_with_what_was_sent_in_the_air(two: Two) -> None:
    """Whichever of the two lands, it is one that was sent; the note keeps the greater size."""
    name = "dia-2026-12-26"
    publish(two.backups, name, b"a longer first one")
    dump = nombres.objects_of(name)[0]
    two.storage.late[dump] = Killed()
    with pytest.raises(Killed):
        two.run()
    for file in (two.backups / name).iterdir():
        file.unlink()
    (two.backups / name).rmdir()
    publish(two.backups, name, b"second")
    with pytest.raises(Killed):
        two.run()
    note = two.state["en_el_aire"]
    assert isinstance(note, dict) and len(note["huellas"]) == 2 and note["bytes"] == 18
    two.storage.late.clear()
    two.storage.land()
    two.run()
    assert two.state["en_el_aire"] is None
    assert two.storage.bytes_of(dump) == b"a longer first one"


def test_what_is_there_is_not_what_was_sent(two: Two) -> None:
    publish(two.backups, HOT, b"hot")
    publish(two.backups, "dia-2026-12-26", b"day")
    two.storage.corrupt.add(nombres.objects_of("dia-2026-12-26")[0])
    for _ in range(2):
        report = two.run()
        assert report.uploaded == [] and "is not what was sent" in report.errors[0]
        assert two.mine() == [nombres.objects_of("dia-2026-12-26")[0]]
        assert two.state["en_el_aire"]


# what the other one may have in the air -----------------------------------------------------


def test_the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole(two: Two) -> None:
    turn = turno.Turn(HOUR, two.clock, two.other)
    assert turn.reserved(set()) == FIXED
    sizes = {
        name: two.theirs(name, size)
        for name, size in {
            "caliente-20261228T054000Z": 100,
            "caliente-20261228T044000Z": 400,
            "dia-2026-12-26": 300,
            "previa-20261227T120000Z": 200,
            "globales-20261227T034000Z": 50,
        }.items()
    }
    (two.other.data / "backups" / "copias.jsonl").touch()  # not a copy
    fixed = max(FIXED, 2 * sizes["caliente-20261228T044000Z"])
    assert turn.reserved(set()) == sum(sizes.values()) + fixed
    for name, size in sizes.items():
        both = set(nombres.objects_of(name, ""))
        assert turn.reserved(both) == sum(sizes.values()) - size + fixed
        for one in both:  # half of it is not enough
            assert turn.reserved({one}) == sum(sizes.values()) + fixed
        # nor is an object with the same name of this installation
        assert turn.reserved(set(nombres.objects_of(name))) == sum(sizes.values()) + fixed


def test_the_fixed_part_grows_with_the_greatest_hot_copy(two: Two) -> None:
    size = two.theirs("caliente-20261228T054000Z", FIXED)
    turn = turno.Turn(HOUR, two.clock, two.other)
    whole = set(nombres.objects_of("caliente-20261228T054000Z", ""))
    assert turn.reserved(whole) == 2 * size


@pytest.mark.parametrize("missing", ["backups/globales", "backups"])
def test_a_directory_that_cannot_be_read_defers(two: Two, missing: str) -> None:
    publish(two.backups, HOT, b"hot")
    (two.other.data / "backups" / "globales").rmdir()
    if missing == "backups":
        (two.other.data / "backups").rmdir()
    report = two.run()
    assert report.errors == [] == report.uploaded and two.mine() == []
    why = two.state["aplazada"]
    assert isinstance(why, dict) and "cannot be read" in why["motivo"]
    assert why["hora"] == at(25).isoformat()
    assert two.state["ultimo_ciclo_sin_errores"] is None


@pytest.mark.parametrize("over", [0, 1])
def test_it_admits_over_what_the_other_one_may_have_in_the_air(two: Two, over: int) -> None:
    copy = publish(two.backups, HOT, b"h" * 1000)
    mine = sum((copy.path / f).stat().st_size for f in (local.DUMP, local.MANIFEST))
    theirs = two.theirs("caliente-20261228T054000Z", 500)
    two.fill(BUDGET - mine - theirs - FIXED + over)
    report = two.run()
    if over:
        assert report.uploaded == [] and "does not fit" in report.errors[0]
        assert two.mine() == []
    else:
        assert report.uploaded == [HOT] and two.storage.used == BUDGET - theirs - FIXED


def test_what_it_sends_again_has_to_fit_too(two: Two) -> None:
    publish(two.backups, HOT, b"h" * 1000)
    two.storage.late["*"] = Killed()
    with pytest.raises(Killed):
        two.run()
    two.storage.late.clear()
    two.fill(BUDGET)
    report = two.run()
    assert "does not fit any more" in report.errors[0]
    assert two.mine() == [] and two.state["en_el_aire"]
    two.storage.land()
    assert two.storage.used == BUDGET + 1000  # what one of ours can add, and no more


@pytest.mark.parametrize("which", [local.DUMP, local.MANIFEST])
def test_an_object_over_the_limit_is_not_sent_nor_its_copy(two: Two, which: str) -> None:
    big = {"nota": "n" * LIMIT} if which == local.MANIFEST else {}
    publish(two.backups, HOT, b"h" * (LIMIT + 1 if which == local.DUMP else 1), **big)
    publish(two.backups, "dia-2026-12-26", b"d" * LIMIT)
    publish(two.backups / "globales", "globales-20261227T041000Z", b"roles")
    report = two.run()
    assert report.uploaded == ["dia-2026-12-26", "globales-20261227T041000Z"]
    assert len(report.errors) == 1 and f"over {LIMIT}" in report.errors[0]
    assert two.state["en_el_aire"] is None


# the end of its part of the hour ------------------------------------------------------------


def test_no_upload_starts_from_the_45_on(two: Two) -> None:
    """Neither the next object nor a retry: what was noted stays, and it is no error."""
    publish(two.backups, HOT, b"hot")
    two.clock.now = at(44.9)
    put = two.storage.put_new

    def slow(namespace: str, name: str, path: Path) -> None:
        put(namespace, name, path)
        two.clock.now = at(45)

    two.storage.put_new = slow  # type: ignore[method-assign]
    report = two.run()
    assert report.errors == [] == report.uploaded
    assert two.mine() == [nombres.objects_of(HOT)[0]]
    why = two.state["aplazada"]
    assert isinstance(why, dict) and "minute 45" in why["motivo"]
    assert two.state["en_el_aire"] is None and two.state["ultimo_ciclo_sin_errores"] is None
    two.storage.put_new = put  # type: ignore[method-assign]
    two.clock.now = at(65)
    assert two.run().uploaded == [HOT] and two.state["aplazada"] is None


def test_nor_a_retry(two: Two) -> None:
    publish(two.backups, HOT, b"hot")
    dump = nombres.objects_of(HOT)[0]

    def lost(namespace: str, name: str, path: Path) -> None:
        two.storage.log.append(("PutObject", name))
        two.clock.now = at(45)
        raise Transient("lost")

    two.storage.put_new = lost  # type: ignore[method-assign]
    report = two.run()
    assert two.storage.sent("PutObject") == [dump] and report.errors == []
    note = two.state["en_el_aire"]
    assert isinstance(note, dict) and note["objeto"] == dump


def test_a_state_that_cannot_be_read_is_not_forgotten(two: Two) -> None:
    """It may say what is in the air."""
    publish(two.backups, HOT, b"hot")
    path = two.uploads / upload_state.STATE
    path.write_text("{", encoding="utf-8")
    with pytest.raises(Exception, match="cannot be read"):
        two.run()
    assert path.read_text(encoding="utf-8") == "{" and two.storage.log == []


# who says that the bucket is over its budget (F5K1C-08) -------------------------------------


@pytest.mark.parametrize("something", [True, False], ids=["with a copy", "with nothing"])
def test_the_excess_is_an_error_of_ours_also_with_nothing_to_upload(
    two: Two, something: bool
) -> None:
    if something:
        publish(two.backups, HOT, b"hot")
    two.fill(BUDGET)
    assert not any("holds" in e for e in two.run().errors)
    two.fill(BUDGET + 1)
    report = two.run()
    assert f"the bucket holds {BUDGET + 1} bytes, over the 19 GB" in report.errors
    assert report.uploaded == [] and two.state["ocupado"] == BUDGET + 1


def test_the_other_one_only_writes_it(two: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    """KuCoin's cycle does not change (KI2): over its budget and with nothing to send, it writes
    what the bucket holds and ends without errors."""
    monkeypatch.setattr(nombres, "INSTANCE", INSTANCES["kucoin"])
    two.fill(BUDGET + 1)
    directory = two.other.data / "subidas"
    report = service.Uploader(
        CountedStore(two.storage, RequestBudget(directory / upload_state.COUNTER, clock=two.clock)),
        deletions=two.deletions,
        backups=two.other.data / "backups",
        globals_dir=two.other.data / "backups" / "globales",
        directory=directory,
        clock=two.clock,
    ).run()
    known = upload_state.load(directory / upload_state.STATE)
    assert report.errors == [] and known is not None
    assert known["ocupado"] == BUDGET + 1 and known["ultimo_ciclo_sin_errores"]
    assert not {"aplazada", "en_el_aire"} & known.keys()


NOW = at(60 * 13)
GOOD = {"ocupado": 19 * GB, "ultima_subida_completa": HOUR.isoformat()}


@pytest.mark.parametrize(
    ("theirs", "ours", "problems"),
    [
        ({}, {}, []),
        ({"ocupado": 19 * GB + 1}, {}, ["kucoin: the bucket held 19000000001"]),
        ({}, {"ocupado": 20_100_000_000}, ["kraken: the bucket held 20100000000"]),
        ({"ocupado": 20 * GB}, {"ocupado": 20 * GB}, ["kucoin: the bucket", "kraken: the bucket"]),
        ({"ocupado": None}, {}, ["kucoin: it does not say"]),
        ({}, {"ocupado": "9"}, ["kraken: it does not say"]),
        (None, {}, ["kucoin: "]),
        ({}, None, ["kraken: "]),
        ({"formato": "otro"}, {}, ["kucoin: "]),
        ({"ultima_subida_completa": None}, {}, []),  # it is looked after by its own tools
        ({}, {"ultima_subida_completa": None}, ["kraken: there is no recoverable point"]),
        ({}, {"ultima_subida_completa": "2026-12-28T06:00:00"}, ["kraken: there is no"]),
        (
            {},
            {"ultima_subida_completa": (HOUR - timedelta(seconds=1)).isoformat()},
            ["kraken: its last recoverable point is 13:00:01 old"],
        ),
    ],
)
def test_the_hourly_check(
    two: Two,
    theirs: dict[str, object] | None,
    ours: dict[str, object] | None,
    problems: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vigila, "BUDGET_BYTES", 19 * GB)
    for who, said in ((two.other, theirs), (two.here, ours)):
        if said is not None:
            text = json.dumps(upload_state.empty() | GOOD | said)
            (who.data / "subidas" / upload_state.STATE).write_text(text, encoding="utf-8")
    found = vigila.problems(NOW, two.here, (two.other,))
    assert len(found) == len(problems)
    assert all(f.startswith(p) for f, p in zip(found, problems, strict=True)), found
