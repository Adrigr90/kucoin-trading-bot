"""One upload at a time in the bucket that two installations share (02 §7.11.5, KI4).

KuCoin's upload, which is not touched, takes ``/srv/kbot/subidas/.lock`` at minute 55 of every
hour, for 50 minutes at most. Another installation's takes that same lock, besides its own, only
between the minutes 0 and 45 of an hour by the clock, starts no ``PUT`` from the 45 on, and is
killed by the kernel at the 50 whatever it is doing. If it cannot, it is deferred: it asks the
bucket for nothing, says why in its state, and ends without error.

The lock leaves out processes, not requests: a ``PUT`` whose process died, or whose answer was
lost, can appear later. What KuCoin may have in the air is ``reserved``: what it sends is always a
copy of its disk. What this installation has in the air is one object at most, noted in its state
before it goes out (``service``), and of 500 MB at most, because KuCoin does not know it.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable, Iterator, Set
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kbot.backup import local
from kbot.core.instancia import INSTANCES, KUCOIN, Instance
from kbot.upload.nombres import objects_of

OTHER = INSTANCES[KUCOIN]
LOCK = OTHER.data / "subidas" / ".lock"
CLOSES = 45  # the minute from which no lock is taken and no PUT starts
KILLED = 50  # the minute of the alarm: KuCoin's cycle starts at 55
AFTER_BOOT = timedelta(minutes=15)  # KuCoin's pending cycle goes out at once (Persistent)
OBJECT_LIMIT = 500 * 10**6
GONE = 10**9  # for the copies of the other one that are not on the disk any more
STEP = 1.0  # seconds between two tries of the lock


class Deferred(Exception):
    """This upload, or what is left of it, waits for its next hour."""


class TooLarge(RuntimeError):
    """An object over ``OBJECT_LIMIT``: the design has to be looked at again."""


def _utc() -> datetime:
    return datetime.now(UTC)


def _since_boot() -> float:
    return time.clock_gettime(time.CLOCK_BOOTTIME)  # type: ignore[attr-defined,unused-ignore]


def _try(descriptor: int) -> bool:
    import fcntl  # only on the server, which is Linux

    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _alarm(seconds: float) -> None:
    """The kernel ends this process in that time, even if it waits for the network: nobody
    catches the signal, nobody blocks it and nobody cancels it."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)  # type: ignore[attr-defined,unused-ignore]
    signal.pthread_sigmask(  # type: ignore[attr-defined,unused-ignore]
        signal.SIG_UNBLOCK,  # type: ignore[attr-defined,unused-ignore]
        {signal.SIGALRM},  # type: ignore[attr-defined,unused-ignore]
    )
    signal.setitimer(  # type: ignore[attr-defined,unused-ignore]
        signal.ITIMER_REAL,  # type: ignore[attr-defined,unused-ignore]
        max(seconds, 0.001),  # 0 would cancel it
    )


class Turn:
    """The hour in which this process has the lock."""

    def __init__(self, hour: datetime, clock: Callable[[], datetime], other: Instance) -> None:
        self.hour = hour
        self.clock = clock
        self.other = other

    def check(self) -> None:
        """Whether a ``PUT`` may start now."""
        now = self.clock()
        if not self.hour <= now < self.hour + timedelta(minutes=CLOSES):
            raise Deferred(f"no upload starts from the minute {CLOSES} on")

    def before_put(self, path: Path) -> None:
        """Just before each ``PUT``, also those of a retry."""
        if (size := path.stat().st_size) > OBJECT_LIMIT:
            raise TooLarge(f"{path}: {size} bytes, over {OBJECT_LIMIT}")
        self.check()

    def too_large(self, copy: Path) -> str | None:
        """Why a copy cannot be uploaded at all, not even one of its objects."""
        for name in (local.DUMP, local.MANIFEST):
            if (size := (copy / name).stat().st_size) > OBJECT_LIMIT:
                return f"{name} has {size} bytes, over {OBJECT_LIMIT}: look at 02 §7.11.5 again"
        return None

    def reserved(self, listed: Set[str]) -> int:
        """The bytes of the other installation that may still appear in the bucket, with the
        names that the listing has: those of each of its copies on the disk that is not whole in
        it, whether it was sent or not, and a fixed amount for those that left the disk."""
        backups = self.other.data / "backups"
        waiting = hottest = 0
        try:
            for directory, prefixes in (
                (backups, (local.HOT_PREFIX, local.DAY_PREFIX, local.PREVIA_PREFIX)),
                (backups / "globales", (local.GLOBALS_PREFIX,)),
            ):
                for path in directory.iterdir():
                    if not path.name.startswith(prefixes) or path.is_file():
                        continue
                    size = _size(path / local.DUMP) + _size(path / local.MANIFEST)
                    if path.name.startswith(local.HOT_PREFIX):
                        hottest = max(hottest, size)
                    if not listed.issuperset(objects_of(path.name, self.other.prefix)):
                        waiting += size
        except OSError as error:
            raise Deferred(f"the copies of {self.other.name} cannot be read: {error}") from error
        return waiting + max(GONE, 2 * hottest)


def _size(path: Path) -> int:
    """Of a file of a copy; one that has just been removed is not on the disk any more."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


@contextmanager
def turn(
    lock: Path = LOCK,
    *,
    other: Instance = OTHER,
    clock: Callable[[], datetime] = _utc,
    sleep: Callable[[float], None] = time.sleep,
    since_boot: Callable[[], float] = _since_boot,
    take: Callable[[int], bool] = _try,
    alarm: Callable[[float], None] = _alarm,
) -> Iterator[Turn]:
    """The lock of the other installation, or ``Deferred``. It is opened only to read, so its
    directory needs no permission to write; and never created: without it there is no upload,
    and that is an error (``OSError``). The descriptor is inherited by nobody."""
    if since_boot() < AFTER_BOOT.total_seconds():
        raise Deferred(f"the server started less than {AFTER_BOOT} ago")
    hour = _open_hour(clock())
    descriptor = os.open(lock, os.O_RDONLY)
    try:
        while not take(descriptor):
            sleep(STEP)
            if _open_hour(clock()) != hour:
                raise Deferred("the hour changed while it waited for the other upload")
        now = clock()
        end = now.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=KILLED)
        if now < end:
            alarm((end - now).total_seconds())
        if _open_hour(now) != hour:
            raise Deferred("the hour changed while it waited for the other upload")
        yield Turn(hour, clock, other)
    finally:
        os.close(descriptor)


def _open_hour(now: datetime) -> datetime:
    """The hour of ``now``, if an upload may start in this minute."""
    now = now.astimezone(UTC)
    if now.minute >= CLOSES:
        raise Deferred(f"the minute {now.minute} is out of its part of the hour")
    return now.replace(minute=0, second=0, microsecond=0)
