"""KI4 and KI3 with two real processes: the upload that the server has installed and this one, with
the same lock and the same bucket (02 §7.11.5 and §7.11.9). Only on Linux: ``flock`` and the alarm
of the kernel."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kbot.backup import local
from kbot.upload.nombres import objects_of
from tests.unit.upload.support import counter, publish

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="flock and SIGALRM (Linux)")

REPO = Path(__file__).resolve().parents[3]
# v0.2.19-estadisticas, what the server has since 25 Dec 2026
INSTALLED = "d2ae01a5f313f390b348c3a4f82967e4de28c767"
GB = 10**9
COPY = 80 * 10**6
THEIRS, OURS = "caliente-20261228T004000Z", "caliente-20261228T001000Z"


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The source tree of the installed version."""
    tree = tmp_path_factory.mktemp("installed")
    git = ["git", "-C", str(REPO), "archive", INSTALLED, "src"]
    packed = subprocess.run(git, check=True, capture_output=True).stdout
    with tarfile.open(fileobj=io.BytesIO(packed)) as archive:
        archive.extractall(tree, filter="data")
    return tree / "src"


class Server:
    def __init__(self, root: Path, installed: Path, used: int) -> None:
        self.root, self.installed = root, installed
        self.bucket, self.events = root / "bucket", root / "events"
        for directory in (self.bucket, self.events):
            directory.mkdir()
        with (self.bucket / "otro@objeto").open("wb") as handle:
            handle.truncate(used)  # a file with holes: it takes no room on the disk
        for name, copy in (("kucoin", THEIRS), ("kraken", OURS)):
            (root / name / "backups" / "globales").mkdir(parents=True)
            (root / name / "subidas").mkdir()
            counter(root / name / "subidas")
            publish(root / name / "backups", copy, name[-1].encode() * COPY)
        (root / "kucoin" / "subidas" / ".lock").touch()
        self.alive: list[subprocess.Popen[bytes]] = []

    def start(
        self,
        name: str,
        minute: float = 5,
        killed: float = 50,
        before: Callable[[], None] | None = None,
    ) -> subprocess.Popen[bytes]:
        given: dict[str, object] = {
            "name": name,
            "bucket": str(self.bucket),
            "events": str(self.events),
            "backups": str(self.root / name / "backups"),
            "directory": str(self.root / name / "subidas"),
        }
        source, environment = self.installed, dict(os.environ)
        if name == "kraken":
            source = REPO / "src"
            environment["KBOT_INSTANCIA"] = "kraken"
            other = str(self.root / "kucoin")
            given["turn"] = {"other": other, "minute": minute, "killed": killed}
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("proceso.py")), json.dumps(given)],
            env=environment | {"PYTHONPATH": str(source)},
            preexec_fn=before,
        )
        self.alive.append(process)
        return process

    def hold(self, name: str) -> Path:
        """Its uploads do not end while this file is there."""
        path = self.events / f"{name}.hold"
        path.touch()
        return path

    def wait_for(self, event: str) -> None:
        deadline = time.monotonic() + 60
        while not (self.events / event).exists():
            assert time.monotonic() < deadline, f"{event} did not happen"
            time.sleep(0.02)

    @property
    def used(self) -> int:
        return sum(p.stat().st_size for p in self.bucket.iterdir())

    def has(self, copy: str) -> bool:
        return sum(copy in p.name for p in self.bucket.iterdir()) == 2

    def state(self, name: str) -> dict[str, object]:
        text = (self.root / name / "subidas" / "estado.json").read_text(encoding="utf-8")
        return dict(json.loads(text))


@pytest.fixture
def server(tmp_path: Path, installed: Path, request: pytest.FixtureRequest) -> Iterator[Server]:
    made = Server(tmp_path, installed, request.param)
    yield made
    for process in made.alive:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize(
    ("server", "fits"), [(10 * GB, True), (18_900_000_000, False)], indirect=["server"]
)
def test_ours_waits_for_the_one_that_is_uploading(server: Server, fits: bool) -> None:
    held = server.hold("kucoin")
    theirs = server.start("kucoin")
    server.wait_for("kucoin.put")
    ours = server.start("kraken")
    time.sleep(3)
    assert ours.poll() is None and not (server.events / "kraken.list").exists()
    held.unlink()
    assert theirs.wait(60) == 0 and server.has(THEIRS)
    assert ours.wait(60) == (0 if fits else 1)
    assert server.has(OURS) is fits and server.used <= 19 * GB
    assert ("does not fit" in str(server.state("kraken")["errores"])) is not fits


@pytest.mark.parametrize("server", [17_800_000_000], indirect=True)
def test_theirs_says_that_there_is_another_one_and_repeats_later(server: Server) -> None:
    held = server.hold("kraken")
    ours = server.start("kraken")
    server.wait_for("kraken.put")
    assert server.start("kucoin").wait(60) == 1  # as when it meets another one of its own
    assert not (server.events / "kucoin.list").exists()
    held.unlink()
    assert ours.wait(60) == 0 and server.has(OURS)
    assert server.start("kucoin").wait(60) == 0 and server.has(THEIRS)
    assert server.used <= 19 * GB


@pytest.mark.parametrize("server", [10 * GB], indirect=True)
def test_the_installed_one_does_not_touch_what_is_not_its_own(server: Server) -> None:
    """KI3: it takes away its old copies that nothing verified, and none of Kraken's with the
    same names; and afterwards Kraken's does the same with its own."""
    long_ago = datetime.now(UTC) - timedelta(days=100)
    old = [f"caliente-{long_ago:%Y%m%d}T0{n}4000Z" for n in range(1, 6)]
    for prefix in ("", "kraken/"):
        folder = server.root / "old" / (prefix or "kucoin")
        folder.mkdir(parents=True)
        for name in old:
            made = publish(folder, name, prefix.encode() + b"x")
            for file, target in zip(
                (local.DUMP, local.MANIFEST), objects_of(name, prefix), strict=True
            ):
                kept = server.bucket / target.replace("/", "@")
                shutil.copyfile(made.path / file, kept)
                os.utime(kept, (long_ago.timestamp(), long_ago.timestamp()))
    theirs = {p.name: p.read_bytes() for p in server.bucket.glob("kraken@*")}
    assert len(theirs) == 2 * len(old)
    assert server.start("kucoin").wait(60) == 0 and server.has(THEIRS)
    deleted = (server.events / "kucoin.deleted").read_text(encoding="utf-8").splitlines()
    assert deleted and not any(name.startswith("kraken/") for name in deleted), "KI3"
    assert {p.name: p.read_bytes() for p in server.bucket.glob("kraken@*")} == theirs, "KI3"
    state = server.state("kucoin")
    verified = state["verificadas"]
    assert isinstance(verified, dict)
    inside = {p.name.split("@")[1] for p in server.bucket.glob("caliente@*")}
    assert set(verified) == inside, "KI3"
    # and afterwards ours has the same names, and leaves theirs
    before = {p.name for p in server.bucket.glob("caliente@*")}
    (server.events / "kucoin.deleted").unlink()
    assert server.start("kraken").wait(60) == 0 and server.has(OURS)
    ours = (server.events / "kraken.deleted").read_text(encoding="utf-8").splitlines()
    assert ours and all(name.startswith("kraken/") for name in ours), "KI3"
    assert {p.name for p in server.bucket.glob("caliente@*")} == before, "KI3"


def _deaf() -> None:
    """A process that starts with the signals ignored and blocked, and leaves no core."""
    for number in (signal.SIGTERM, signal.SIGALRM):
        signal.signal(number, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGALRM})


@pytest.mark.parametrize("server", [10 * GB], indirect=True)
def test_the_kernel_ends_an_upload_that_hangs(server: Server) -> None:
    """At the minute of the alarm the lock is free, whatever the process does; and what was in the
    air is noted, and goes out again with the same name."""
    held = server.hold("kraken")
    ours = server.start("kraken", minute=44.8, killed=44.95, before=_deaf)
    server.wait_for("kraken.put")
    ours.send_signal(signal.SIGTERM)
    started = time.monotonic()
    assert ours.wait(60) == -signal.SIGALRM and time.monotonic() - started < 15
    held.unlink()
    assert server.start("kucoin").wait(60) == 0 and server.has(THEIRS)
    note = server.state("kraken")["en_el_aire"]
    assert isinstance(note, dict)
    assert note["objeto"] == f"kraken/caliente/{OURS}/{local.DUMP}" and note["bytes"] == COPY
    assert server.start("kraken").wait(60) == 0 and server.has(OURS)
    assert server.state("kraken")["en_el_aire"] is None


@pytest.mark.parametrize("server", [10 * GB], indirect=True)
def test_out_of_its_part_of_the_hour_it_is_deferred(server: Server) -> None:
    before = server.used
    assert server.start("kraken", minute=46).wait(60) == 0
    assert server.used == before and not (server.events / "kraken.list").exists()
    why = server.state("kraken")["aplazada"]
    assert isinstance(why, dict) and "minute 46" in why["motivo"]


@pytest.mark.parametrize("server", [10 * GB], indirect=True)
def test_without_the_lock_of_the_other_one_there_is_no_upload(server: Server) -> None:
    lock = server.root / "kucoin" / "subidas" / ".lock"
    lock.unlink()
    assert server.start("kraken").wait(60) == 1
    assert not lock.exists() and not (server.events / "kraken.list").exists()
