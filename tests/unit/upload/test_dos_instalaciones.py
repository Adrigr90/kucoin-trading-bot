"""KI3 (02 §7.11.8): in the bucket that they share, each installation lists, verifies and deletes
only its own, also when the names of their copies are the same; and its space is that of both. With
the code that the server has installed, in ``test_turno_linux``."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbot.backup import local
from kbot.core.instancia import INSTANCES
from kbot.upload import nombres, service, turno
from kbot.upload import state as upload_state
from kbot.upload.budget import RequestBudget
from kbot.upload.store import CountedStore
from tests.unit.upload.support import (
    Clock,
    FakeDeletions,
    FakeObjectStorage,
    counter,
    hot_name,
    publish,
)

MONDAY = datetime(2026, 11, 30, tzinfo=UTC)
DAYS = 3
LOST = (30, 61)  # the hours in which both have lost their state


def exige(condition: bool, what: str) -> None:
    assert condition, f"KI3 | {what}"


class Side:
    """One installation, with its disk, its state and the calls that it has made."""

    def __init__(self, name: str, root: Path, storage: FakeObjectStorage, clock: Clock) -> None:
        self.instance = INSTANCES[name]
        self.storage, self.clock = storage, clock
        self.data = root / name
        self.backups, self.uploads = self.data / "backups", self.data / "subidas"
        (self.backups / "globales").mkdir(parents=True)
        self.uploads.mkdir()
        counter(self.uploads)
        self.calls: list[tuple[str, str]] = []
        self.made: set[str] = set()

    def copies(self, name: str, payload: bytes) -> None:
        directory = self.backups
        if name.startswith(local.GLOBALS_PREFIX):
            directory /= "globales"
        publish(directory, name, payload)
        self.made.add(name)
        for old in local.hot_to_delete(sorted(p.name for p in self.backups.glob("caliente-*"))):
            shutil.rmtree(self.backups / old)

    def run(self, monkeypatch: pytest.MonkeyPatch, other: Side | None) -> service.Report:
        monkeypatch.setattr(nombres, "INSTANCE", self.instance)
        turn = None
        if other is not None:
            hour = self.clock.now.replace(minute=0)
            whose = type(other.instance)(**vars(other.instance) | {"data": other.data})
            turn = turno.Turn(hour, self.clock, whose)
        budget = RequestBudget(self.uploads / upload_state.COUNTER, clock=self.clock)
        before = len(self.storage.log)
        report = service.Uploader(
            CountedStore(self.storage, budget, None if turn is None else turn.before_put),
            deletions=FakeDeletions(),
            backups=self.backups,
            globals_dir=self.backups / "globales",
            directory=self.uploads,
            clock=self.clock,
            turn=turn,
        ).run()
        self.calls += self.storage.log[before:]
        exige(set(report.deleted) <= self.made, f"{self.instance.name} deletes what it never made")
        return report

    @property
    def state(self) -> dict[str, object]:
        loaded = upload_state.load(self.uploads / upload_state.STATE)
        assert loaded is not None
        return loaded


def test_each_one_keeps_to_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock(MONDAY)
    storage = FakeObjectStorage(clock=clock)
    kucoin, kraken = (Side(n, tmp_path, storage, clock) for n in ("kucoin", "kraken"))
    for hour in range(24 * DAYS):
        moment = MONDAY + timedelta(hours=hour)
        clock.now = moment
        if hour in LOST:  # it is made again from the manifests of the bucket
            for side in (kucoin, kraken):
                (side.uploads / upload_state.STATE).unlink()
        both = [kucoin] if hour % 6 else [kucoin, kraken]
        for side in both:
            # the same names, with other bytes
            side.copies(hot_name(moment), f"{side.instance.name} {hour}".encode())
            if hour % 24 == 6:
                sealed = f"dia-{(moment - timedelta(days=3)).date().isoformat()}"
                side.copies(sealed, f"{side.instance.name} {sealed}".encode())
            if hour == 0:  # with a name that the other one does not have
                side.copies(
                    f"previa-20261130T0{both.index(side)}3000Z", side.instance.name.encode()
                )
            if hour == 12:
                side.copies("globales-20261130T120000Z", side.instance.name.encode())
        if kraken in both:
            clock.now = moment + timedelta(minutes=25)
            assert kraken.run(monkeypatch, kucoin).errors == []
        clock.now = moment + timedelta(minutes=55)
        assert kucoin.run(monkeypatch, None).errors == []
        exige(
            kucoin.state["ocupado"] == storage.used,
            "the space of the last listing is not that of the two",
        )
    for side in (kucoin, kraken):
        named = [(what, name) for what, name in side.calls if name]
        own = [name.startswith("kraken/") == (side is kraken) for _, name in named]
        exige(all(own), f"{side.instance.name} has asked for an object of the other one")
        done = {what for what, _ in named}
        assert {"PutObject", "GetObject", "DeleteObject"} <= done, side.instance.name
        verified = side.state["verificadas"]
        assert isinstance(verified, dict)
        mine = {n for copy in verified for n in nombres.objects_of(copy, side.instance.prefix)}
        # what was there when the state was lost, and is not on the disk, waits to be deleted
        exige(
            mine <= set(storage.current_names()), f"{side.instance.name} counts what is not there"
        )
        for copy in verified:
            dump = nombres.objects_of(copy, side.instance.prefix)[0]
            exige(
                storage.bytes_of(dump).startswith(side.instance.name.encode()),
                f"{copy} has the bytes of the other one",
            )
    shared = set(kucoin.state["verificadas"]) & set(kraken.state["verificadas"])  # type: ignore[call-overload]
    assert len(shared) > DAYS, "the names have to coincide, or this proves nothing"
