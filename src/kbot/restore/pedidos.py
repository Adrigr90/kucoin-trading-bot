"""The life of a request of the integral restore, as ``root`` (02 §13.1, point 4, E4c-4a,
point 4; E4C4-03 and E4C4-04).

The PC uploads into ``subidas/<id>/`` and publishes ``pedido.json`` at once, by renaming it.
For each request, in the order of its identifier:

1. **it is taken:** its state ``tomado`` is written durably in ``pedidos/<id>.json`` and
   ``subidas/<id>/`` is renamed to ``tomados/<id>/``, in the same image. The rename is atomic,
   takes no space, removes the request from what triggers the unit and leaves it out of reach
   of ``kbot_sync``. A request whose identifier already has a state is removed without
   touching that state;
2. **it is prepared and restored** (``kbot.restore.inputs`` and ``kbot.restore.steps``);
3. **it is confirmed:** the result and the terminal state are written durably. A terminal
   state is never overwritten;
4. **it is cleaned:** its inputs, plain, go;
5. **it is published** for the PC, after the cleaning.

``sanitize`` runs at every boot and every hour: a state that is not terminal without a run
under way becomes ``cortada``, every residue goes, and a confirmed result not yet published is
published. A run that was cut is never resumed: the PC makes a new request."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kbot.restore import inputs

TERMINAL = frozenset({"completa", "parcial", "fallida", "rechazada", "cortada"})
STALE = timedelta(hours=24)


class StateError(Exception):
    """A terminal state cannot change."""


@dataclass(frozen=True)
class Paths:
    image: Path = Path("/srv/kbot/sftp/restauracion")
    restore: Path = Path("/srv/kbot/restore")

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
    set_state(paths, request_id, "tomado")
    source.rename(paths.taken / request_id)
    _sync(paths.uploads)
    _sync(paths.taken)
    return True


def confirm(paths: Paths, request_id: str, result: dict[str, Any]) -> None:
    """Step 3: the result, then its terminal state, both durable."""
    estado = result.get("estado")
    if estado not in TERMINAL:
        raise ValueError(f"not a terminal state: {estado}")
    write_durably(paths.results / f"{request_id}.json", result)
    set_state(paths, request_id, estado, confirmado=True)


def clean(paths: Paths, request_id: str) -> None:
    """Step 4: the inputs of the request, plain, in the image and in the restore area."""
    for directory in (paths.taken / request_id, paths.inputs / request_id):
        shutil.rmtree(directory, ignore_errors=True)


def publish(paths: Paths, request_id: str) -> None:
    """Step 5: the confirmed result, for the PC, after the cleaning."""
    result = json.loads((paths.results / f"{request_id}.json").read_text(encoding="utf-8"))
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
        if current.get("estado") not in TERMINAL and not running:
            set_state(paths, request_id, "cortada")
            current = state(paths, request_id) or current
            done.append(f"{request_id}: cortada")
        if current.get("estado") in TERMINAL:
            if (paths.taken / request_id).exists() or (paths.inputs / request_id).exists():
                clean(paths, request_id)
                done.append(f"{request_id}: cleaned")
            if current.get("confirmado") and not current.get("publicado"):
                publish(paths, request_id)
                done.append(f"{request_id}: published")
            elif current.get("estado") == "cortada" and not current.get("publicado"):
                write_durably(
                    paths.results / f"{request_id}.json",
                    {"formato": "kbot-restauracion-1", "estado": "cortada", "id": request_id},
                )
                set_state_flag(paths, request_id, confirmado=True)
                publish(paths, request_id)
                done.append(f"{request_id}: published as cut")
    if not running and paths.inputs.is_dir():
        for leftover in paths.inputs.iterdir():
            shutil.rmtree(leftover, ignore_errors=True)
            done.append(f"{leftover.name}: input removed")
    if paths.uploads.is_dir():
        for entry in paths.uploads.iterdir():
            age = now - datetime.fromtimestamp(entry.stat().st_mtime, UTC)
            if not (entry / inputs.REQUEST).exists() and age > STALE:
                shutil.rmtree(entry, ignore_errors=True)
                done.append(f"{entry.name}: stale upload removed")
    return done


def set_state_flag(paths: Paths, request_id: str, **flags: Any) -> None:
    """Flags of a request (confirmed, published) that do not change its state."""
    current = state(paths, request_id) or {"id": request_id, "historia": []}
    current.update(flags)
    write_durably(paths.states / f"{request_id}.json", current)
