"""One upload cycle as a real process, of whichever version of kbot PYTHONPATH says, against a
bucket that is a directory (``test_turno_linux``). Its argument is a JSON with:

* ``bucket``: one file per object, whose size is what the bucket says it holds;
* ``backups`` and ``directory``: of the installation of this process;
* ``events``: it writes there ``<name>.list`` and ``<name>.put`` when it asks for each, and a PUT
  does not end while ``<name>.hold`` is there. In ``<name>.deleted``, what it deletes;
* ``turn``, only of an installation that shares the bucket: the data of the other one, the minute
  that its clock says when it starts, and the minute of its alarm.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import os
import shutil
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kbot.upload import __main__ as program
from kbot.upload import borrados, service
from kbot.upload.oci_store import OciStore
from kbot.upload.store import AlreadyExists, NotFound, Version


class DiskBucket:
    def __init__(self, given: dict[str, Any]) -> None:
        self.root = Path(given["bucket"])
        self.events, self.name = Path(given["events"]), given["name"]

    def _path(self, name: str) -> Path:
        return self.root / name.replace("/", "@")

    def _event(self, what: str) -> None:
        (self.events / f"{self.name}.{what}").touch()

    def namespace(self) -> str:
        return "ns"

    def versioning_enabled(self, namespace: str) -> bool:
        return True

    def list_versions(self, namespace: str, page: str | None) -> tuple[list[Version], None]:
        self._event("list")
        found = []
        for path in sorted(self.root.iterdir()):
            stat = path.stat()
            moment = datetime.fromtimestamp(stat.st_mtime, UTC)
            name, version = path.name.replace("@", "/"), str(stat.st_ino)
            found.append(Version(name, version, stat.st_size, moment, False, version))
        return found, None

    def put_new(self, namespace: str, name: str, path: Path) -> None:
        sent = self.events / f"{self.name}.sending"  # it is in the bucket when it is whole
        shutil.copyfile(path, sent)
        self._event("put")
        while (self.events / f"{self.name}.hold").exists():
            time.sleep(0.02)
        try:
            os.link(sent, self._path(name))
        except FileExistsError as error:
            raise AlreadyExists(name) from error
        finally:
            sent.unlink()

    def read(self, namespace: str, name: str) -> tuple[str | None, Iterator[bytes]]:
        path = self._path(name)
        if not path.exists():
            raise NotFound(name)
        return str(path.stat().st_ino), iter([path.read_bytes()])

    def delete(self, namespace: str, name: str, if_match: str | None = None) -> None:
        with (self.events / f"{self.name}.deleted").open("a", encoding="utf-8") as log:
            log.write(name + "\n")
        self._path(name).unlink()


class NoIntentions:
    def __init__(self, dsn: str) -> None: ...

    def pending(self) -> list[Any]:
        return []

    def has_intent(self, name: str) -> bool:
        return False


def main(given: dict[str, Any]) -> int:
    backups = Path(given["backups"])
    defaults = service.Uploader.__init__.__kwdefaults__
    defaults.update(backups=backups, globals_dir=backups / "globales")
    OciStore.from_instance = classmethod(lambda cls: DiskBucket(given))  # type: ignore[assignment]
    borrados.PgAuthority = NoIntentions  # type: ignore[assignment,misc]
    directory = Path(given["directory"])
    if (turn := given.get("turn")) is None:
        return program.run(directory)
    from kbot.core.instancia import INSTANCES
    from kbot.upload import turno

    turno.KILLED = turn["killed"]  # type: ignore[misc]
    start = datetime.now(UTC)
    shown = start.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=turn["minute"])
    other = dataclasses.replace(INSTANCES["kucoin"], data=Path(turn["other"]))
    return program.run(
        directory,
        functools.partial(
            turno.turn,
            other.data / "subidas" / ".lock",
            other=other,
            clock=lambda: datetime.now(UTC) + (shown - start),
            since_boot=lambda: 86_400.0,
        ),
    )


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))
