"""``python -m kbot.upload run``: one upload cycle, as kbot_upload (02 §13.1, point 4, E4c-2).
``python -m kbot.upload vigila``: what the states of the two installations say (02 §7.11.5).

Exit 0 when the cycle had no error, 1 otherwise; the errors are in the log and in
/srv/kbot/subidas/estado.json. An upload that waits for its hour is not an error.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path

import structlog

from kbot.core.instancia import INSTANCE, KUCOIN
from kbot.upload import borrados, durable, state, turno, vigila
from kbot.upload.budget import RequestBudget
from kbot.upload.service import Uploader
from kbot.upload.store import CountedStore, StoreError

log = structlog.get_logger()


@contextmanager
def _exclusive(directory: Path) -> Iterator[bool]:
    """Two cycles never run at once (a lock the system releases when the process ends)."""
    import fcntl  # only on the server, which is Linux

    descriptor = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


def run(
    directory: Path = state.UPLOAD_DIR,
    take_turn: Callable[[], AbstractContextManager[turno.Turn]] = turno.turn,
) -> int:
    with _exclusive(directory) as alone:
        if not alone:
            log.error("upload_failed", error="another upload cycle is running")
            return 1
        if INSTANCE.name == KUCOIN:
            return _cycle(directory, None)
        try:
            with take_turn() as turn:
                return _cycle(directory, turn)
        except turno.Deferred as why:
            _defer(directory, str(why))
            return 0
        # the lock of the other one is not there, or our state cannot be read
        except (OSError, durable.PersistenceError) as error:
            log.error("upload_failed", error=f"{type(error).__name__}: {error}")
            return 1


def _defer(directory: Path, why: str) -> None:
    """The bucket was asked for nothing: only the state says so."""
    log.warning("upload_deferred", reason=why)
    path = directory / state.STATE
    known = state.load_or_new(path)
    known["aplazada"] = {"motivo": why, "hora": datetime.now(UTC).isoformat()}
    durable.write_json(path, known)


def _cycle(directory: Path, turn: turno.Turn | None) -> int:
    from kbot.upload.oci_store import OciStore

    try:
        store = OciStore.from_instance()
    except StoreError as error:
        log.error("upload_failed", error=str(error))
        return 1
    except Exception as error:  # the instance principal could not be obtained
        log.error("upload_failed", error=f"{type(error).__name__}: {error}")
        return 1
    budget = RequestBudget(directory / state.COUNTER)
    uploader = Uploader(
        CountedStore(store, budget, None if turn is None else turn.before_put),
        deletions=borrados.PgAuthority(os.environ.get("KBOT_UPLOAD_DSN", borrados.DSN)),
        directory=directory,
        turn=turn,
    )
    report = uploader.run()
    for copy in report.uploaded:
        log.info("copy_uploaded", copy=copy)
    for copy in report.deleted:
        log.info("copy_deleted", copy=copy)
    for copy in report.not_admitted:
        log.warning("copy_not_admitted", copy=copy)
    if deferred := uploader.state.get("aplazada"):
        log.warning("upload_deferred", reason=deferred["motivo"])
    for error in report.errors:
        log.error("upload_error", error=error)
    return 1 if report.errors else 0


def check() -> int:
    """No network, and no lock: it reads two files."""
    problems = vigila.problems(datetime.now(UTC))
    for problem in problems:
        log.error("bucket_problem", error=problem)
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="upload of the copies to Object Storage (E4c-2)")
    parser.add_argument("command", choices=("run", "vigila"))
    return check() if parser.parse_args(argv).command == "vigila" else run()


if __name__ == "__main__":
    sys.exit(main())
