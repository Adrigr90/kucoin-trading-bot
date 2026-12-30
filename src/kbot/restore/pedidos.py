"""The life of a request of the integral restore, as ``root`` (02 §13.1, point 4, E4c-4a,
point 4; E4C4-03 and E4C4-04).

The PC uploads everything, ``pedido.json`` included, into ``subidas/<id>.parcial/``, and
publishes the request at once by renaming that directory to ``subidas/<id>/``. The rename
happens in ``subidas/`` itself, which is what the ``.path`` unit watches: inotify does not see
a rename inside a subdirectory. For each request, in the order of its identifier:

1. **it is taken:** its state ``tomado`` is written durably in ``pedidos/<id>.json`` and
   ``subidas/<id>/`` is renamed to ``tomados/<id>/``, in the same image. The rename is atomic,
   takes no space, removes the request from what triggers the unit and leaves it out of reach
   of ``kbot_sync``. A request whose identifier already has a state is removed without
   touching that state;
2. **it is prepared and restored** (``kbot.restore.inputs`` and ``kbot.restore.steps``);
3. **it is confirmed:** the result, kept private, and then the terminal state are written
   durably, and only then is the result offered in ``resultados/`` to the readers of the
   server (E4C4-13). A terminal state is never overwritten, nor an offered result changed;
4. **it is cleaned:** its inputs, plain, go;
5. **it is published** for the PC, after the cleaning.

Whatever is offered or published was made durable again just before, with its terminal state
(E4C4-10). ``sanitize`` runs at every boot and every hour: a state that is not terminal without
a run under way becomes ``cortada``, every residue goes, and a confirmed result not yet offered
or published is offered and published. A run that was cut is never resumed: the PC makes a new
request. The rehearsal (``tipo: ensayo``) keeps its states here too, but nothing of it is
published for the PC."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kbot.core.instancia import INSTANCE
from kbot.restore import inputs

TERMINAL = frozenset({"completa", "parcial", "fallida", "rechazada", "cortada"})
STALE = timedelta(hours=24)


class StateError(Exception):
    """A terminal state cannot change."""


@dataclass(frozen=True)
class Paths:
    image: Path = INSTANCE.data / "sftp/restauracion"
    restore: Path = INSTANCE.data / "restore"

    @property
    def uploads(self) -> Path:
        return self.image / "subidas"

    @property
    def taken(self) -> Path:
        return self.image / "tomados"

    @property
    def published(self) -> Path:
        return self.image / "resultados"

    @property
    def states(self) -> Path:
        return self.restore / "pedidos"

    @property
    def results(self) -> Path:
        return self.restore / "resultados"

    @property
    def inputs(self) -> Path:
        return self.restore / "entrada"

    def private_result(self, request_id: str) -> Path:
        """Where a result waits for its terminal state, among the states (``root``, 0700),
        where no reader looks (E4C4-13). Not ``.json``: it is not a state."""
        return self.states / f"{request_id}.resultado"

    @property
    def isolated(self) -> Path:
        """The only directory ``kbot_restore`` writes: its cluster, its socket, its work."""
        return self.restore / "aislado"

    @property
    def lock(self) -> Path:
        return self.restore / "candado"


def _sync(path: Path) -> None:
    if os.name == "nt" and path.is_dir():  # the server is Linux; Windows cannot sync a directory
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) if path.is_dir() else os.O_RDWR
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_durably(path: Path, data: dict[str, Any], mode: int = 0o640) -> None:
    """A temporary file, synced, renamed over ``path``, and its directory synced."""
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(descriptor, (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)
    _sync(path.parent)


def state(paths: Paths, request_id: str) -> dict[str, Any] | None:
    path = paths.states / f"{request_id}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def set_state(paths: Paths, request_id: str, estado: str, **extra: Any) -> dict[str, Any]:
    """Writes the state of a request durably; a terminal state never changes."""
    current = state(paths, request_id) or {"id": request_id, "historia": []}
    if current.get("estado") in TERMINAL:
        raise StateError(f"{request_id} is already {current['estado']}")
    current["estado"] = estado
    current["historia"].append({"estado": estado, "hora": datetime.now(UTC).isoformat()})
    current.update(extra)
    write_durably(paths.states / f"{request_id}.json", current)
    return current


def pending(paths: Paths) -> list[str]:
    """The published requests waiting in ``subidas/``, by identifier."""
    if not paths.uploads.is_dir():
        return []
    found = []
    for entry in sorted(paths.uploads.iterdir()):
        request = entry / inputs.REQUEST
        well_named = inputs.REQUEST_ID.fullmatch(entry.name) is not None
        directory = entry.is_dir() and not entry.is_symlink()
        if well_named and directory and request.is_file() and not request.is_symlink():
            found.append(entry.name)
    return found


def take(paths: Paths, request_id: str) -> bool:
    """Takes a request (step 1). False when its identifier already had a state: the upload
    is removed and that state is left as it was."""
    source = paths.uploads / request_id
    if state(paths, request_id) is not None:
        shutil.rmtree(source, ignore_errors=True)
        return False
    set_state(paths, request_id, "tomado", tipo="integral")
    source.rename(paths.taken / request_id)
    _sync(paths.uploads)
    _sync(paths.taken)
    return True


def confirm(paths: Paths, request_id: str, result: dict[str, Any]) -> None:
    """Step 3: the result, kept private, then its terminal state, both durable; only then is
    the result offered to the readers of the server (E4C4-13).

    ``resultados/`` is what other code reads as final: E4c-4b, and the check of the
    rehearsal. A result written there before its terminal state was confirmed could be read
    as ``completa`` and turned into ``cortada`` after a cut. So the result waits in the private
    directory of the states (``pedidos/<id>.resultado``), where no reader looks, until the
    terminal state is durable."""
    estado = result.get("estado")
    if estado not in TERMINAL:
        raise ValueError(f"not a terminal state: {estado}")
    write_durably(paths.private_result(request_id), result)
    set_state(paths, request_id, estado, confirmado=True)
    offer(paths, request_id)


def _confirmed(paths: Paths, request_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The terminal, confirmed state and its private result, which must agree."""
    current = state(paths, request_id)
    if current is None or current.get("estado") not in TERMINAL or not current.get("confirmado"):
        raise StateError(f"{request_id} is not confirmed")
    result = json.loads(paths.private_result(request_id).read_text(encoding="utf-8"))
    if result.get("estado") != current["estado"]:
        raise StateError(f"{request_id}: its result is not its state")
    return current, result


def offer(paths: Paths, request_id: str) -> None:
    """The confirmed result, for the readers of the server (``resultados/``): only from a
    terminal state that it has just made durable again itself (E4C4-10), and never over a
    result already offered, which no recovery changes (E4C4-13)."""
    current, result = _confirmed(paths, request_id)
    offered = paths.results / f"{request_id}.json"
    if offered.exists():
        if json.loads(offered.read_text(encoding="utf-8")) != result:
            raise StateError(f"{request_id}: a result already offered never changes")
    else:
        write_durably(paths.private_result(request_id), result)
        write_durably(paths.states / f"{request_id}.json", current)
        write_durably(offered, result)
    if not current.get("ofrecido"):
        set_state_flag(paths, request_id, ofrecido=True)


def clean(paths: Paths, request_id: str) -> None:
    """Step 4: the inputs of the request, plain, in the image and in the restore area."""
    for directory in (paths.taken / request_id, paths.inputs / request_id):
        if directory.is_symlink():  # never followed: the link itself goes
            directory.unlink()
        shutil.rmtree(directory, ignore_errors=True)


def publish(paths: Paths, request_id: str) -> None:
    """Step 5: the confirmed result, for the PC, after the cleaning.

    It announces only what it has just made durable itself (E4C4-10). A write whose last
    ``fsync`` failed leaves its file visible but perhaps not on the disk, and a recovery that
    published it could later see the older state come back, and publish another result over
    it. So the result and its terminal state are written again, each one synced with its
    directory, before the result is published; if that fails, nothing is published, and the
    next sanitizing tries again."""
    current, result = _confirmed(paths, request_id)
    if not current.get("ofrecido"):
        raise StateError(f"{request_id} is not offered yet")
    write_durably(paths.private_result(request_id), result)
    write_durably(paths.states / f"{request_id}.json", current)
    write_durably(paths.published / f"{request_id}.json", result)
    set_state_flag(paths, request_id, publicado=True)


def _states(paths: Paths) -> Iterator[dict[str, Any]]:
    if paths.states.is_dir():
        for path in sorted(paths.states.glob("*.json")):
            yield json.loads(path.read_text(encoding="utf-8"))


def sanitize(paths: Paths, running: bool, now: datetime | None = None) -> list[str]:
    """At every boot and every hour, with the lock of the cluster. Returns what it did."""
    now = now or datetime.now(UTC)
    done = []
    for current in list(_states(paths)):
        request_id = current["id"]
        try:
            if current.get("estado") not in TERMINAL and not running:
                set_state(paths, request_id, "cortada")
                current = state(paths, request_id) or current
                done.append(f"{request_id}: cortada")
        except OSError as error:
            done.append(f"{request_id}: not marked cortada, not durable yet ({error})")
            continue
        if current.get("estado") in TERMINAL:
            if (paths.taken / request_id).exists() or (paths.inputs / request_id).exists():
                clean(paths, request_id)
                done.append(f"{request_id}: cleaned")
            for_the_pc = current.get("tipo") != "ensayo"
            try:
                if not current.get("confirmado") and current.get("estado") == "cortada":
                    # Over whatever result a cut left private, which nobody has read.
                    write_durably(
                        paths.private_result(request_id),
                        {
                            "formato": "kbot-restauracion-1",
                            "estado": "cortada",
                            "id": request_id,
                            "tipo": current.get("tipo"),
                        },
                    )
                    set_state_flag(paths, request_id, confirmado=True)
                    current = state(paths, request_id) or current
                    done.append(f"{request_id}: confirmed as cut")
                if current.get("confirmado") and not current.get("ofrecido"):
                    offer(paths, request_id)
                    current = state(paths, request_id) or current
                    done.append(f"{request_id}: offered")
                if for_the_pc and current.get("ofrecido") and not current.get("publicado"):
                    publish(paths, request_id)
                    done.append(f"{request_id}: published")
            except OSError as error:
                # Not durable yet: nothing of it is announced; the next sanitizing tries again.
                done.append(f"{request_id}: not offered nor published, not durable yet ({error})")
    if not running and paths.inputs.is_dir():
        for leftover in paths.inputs.iterdir():
            shutil.rmtree(leftover, ignore_errors=True)
            done.append(f"{leftover.name}: input removed")
    if paths.uploads.is_dir():
        waiting = set(pending(paths))
        for entry in paths.uploads.iterdir():
            age = now - datetime.fromtimestamp(entry.lstat().st_mtime, UTC)
            if entry.name not in waiting and age > STALE:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                done.append(f"{entry.name}: stale upload removed")
    return done


def set_state_flag(paths: Paths, request_id: str, **flags: Any) -> None:
    """Flags of a request (confirmed, published) that do not change its state."""
    current = state(paths, request_id) or {"id": request_id, "historia": []}
    current.update(flags)
    write_durably(paths.states / f"{request_id}.json", current)
