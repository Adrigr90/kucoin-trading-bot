"""What a restore reads, and how it is authenticated (02 §13.1, point 4, E4c-4a, point 2).

It runs as ``root``, before anything of the restore. Nothing that ``kbot_restore`` reads is in
a place another user can change after it was checked: every input is copied, without
following links, into a new file that this process writes, and the SHA-256 is computed on
that copy, the one that will be used. Then:

* a dump (the hot copy, a day copy or the global objects) has to be the plain dump that the
  register of the copies (``registro.jsonl``, written only by ``kbot_backup``) holds for that
  copy, with the manifest that the same entry vouches for;
* a day copy has, besides, to be one that the manifest of the hot copy pins: the SHA-256 of
  its encrypted dump and of its manifest (E4C4-01).

Anything else raises ``Refused`` before any SQL runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kbot.core.instancia import INSTANCE, KUCOIN

NAMED_SINCE = "0011"  # the head from which a base, and its copies, say whose they are
CHUNK = 1 << 20
BINARY = getattr(os, "O_BINARY", 0)  # Windows, where the tests also run: never text mode
READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | BINARY  # never through a link
CHECK_EVERY = 64  # chunks: the free space is checked every 64 MiB copied
MAX_DUMP = 4 << 30
MAX_MANIFEST = 64 << 20
MAX_REQUEST = 1 << 20
REQUEST = "pedido.json"
REQUEST_FORMAT = "kbot-pedido-1"
REQUEST_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
HOT = re.compile(r"caliente-[0-9]{8}T[0-9]{6}Z")
DAY = re.compile(r"dia-[0-9]{4}-[0-9]{2}-[0-9]{2}")
GLOBALS = re.compile(r"globales-[0-9]{8}T[0-9]{6}Z")
SHA256 = re.compile(r"[0-9a-f]{64}")
AGE_RECIPIENT = re.compile(r"age1[0-9a-z]{58}")
DUMP_SUFFIX = ".volcado"
MANIFEST_SUFFIX = ".manifiesto.json"


class Refused(Exception):
    """An input that is not what the register vouches for, or a request that is not
    well formed. Nothing of the restore has run."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def private_copy(
    source: Path, target: Path, limit: int, check: Callable[[], None] | None = None
) -> str:
    """Copies a regular file into ``target``, a new file that this process writes
    (``0640``), without following a link and refusing more than ``limit`` bytes. Returns
    the SHA-256 of the copy, read back from it. ``check`` runs every ``CHECK_EVERY`` chunks,
    and what it raises removes the copy (the floor of the free space, E4C4-06)."""
    try:
        descriptor = os.open(source, READ)
    except OSError as error:
        raise Refused(f"{source.name}: cannot be read as a regular file ({error})") from None
    try:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            raise Refused(f"{source.name}: not a regular file")
        if status.st_size > limit:
            raise Refused(f"{source.name}: {status.st_size} bytes, over the limit of {limit}")
        written = chunks = 0
        out = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | BINARY, 0o640)
        try:
            while chunk := os.read(descriptor, CHUNK):
                written += len(chunk)
                if written > limit:
                    raise Refused(f"{source.name}: grew over the limit of {limit} bytes")
                chunks += 1
                if check is not None and chunks % CHECK_EVERY == 0:
                    check()
                os.write(out, chunk)
            os.fsync(out)
        finally:
            os.close(out)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    finally:
        os.close(descriptor)
    return sha256_file(target)


def _manifest(path: Path) -> dict[str, Any]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Refused(f"{path.name}: not a readable manifest ({error})") from None
    if not isinstance(manifest, dict):
        raise Refused(f"{path.name}: not a manifest")
    return manifest


def _of_this_installation(name: str, manifest: Mapping[str, Any]) -> None:
    """A copy says whose it is (02 §7.11.2). One that does not is from before there were two:
    KuCoin's, and of a head without ``market.exchange``."""
    if "instancia" in manifest:
        if manifest["instancia"] != INSTANCE.name:
            raise Refused(f"{name}: a copy of {manifest['instancia']!r}, not of {INSTANCE.name}")
        return
    versions = manifest.get("versiones")
    heads = versions.get("alembic") if isinstance(versions, dict) else None
    old = isinstance(heads, list) and all(isinstance(h, str) and h < NAMED_SINCE for h in heads)
    if INSTANCE.name != KUCOIN or not heads or not old:
        raise Refused(f"{name}: the manifest does not say of which installation it is")


def authenticate_dump(
    entries: Sequence[Mapping[str, Any]], name: str, dump: Path, manifest: Path
) -> dict[str, Any]:
    """The manifest of a copy whose private plain dump and manifest are the ones its entry of
    the register vouches for. Several entries may have the name (a day copy made again):
    the manifest decides which one."""
    manifest_sha256 = sha256_file(manifest)
    entry = next(
        (
            e
            for e in entries
            if e.get("copia") == name and e.get("sha256_manifiesto") == manifest_sha256
        ),
        None,
    )
    if entry is None:
        raise Refused(f"{name}: no entry of the register vouches for this manifest")
    if sha256_file(dump) != entry.get("sha256_claro"):
        raise Refused(f"{name}: the plain dump is not the registered one")
    parsed = _manifest(manifest)
    volcado = parsed.get("volcado")
    if parsed.get("nombre") != name or not isinstance(volcado, dict):
        raise Refused(f"{name}: the manifest is of another copy")
    if volcado.get("sha256_claro") != entry.get("sha256_claro"):
        raise Refused(f"{name}: the manifest and the register disagree")
    _of_this_installation(name, parsed)
    return parsed


def authenticate_day_copy(
    entries: Sequence[Mapping[str, Any]], pinned: Mapping[str, Any], dump: Path, manifest: Path
) -> dict[str, Any]:
    """A day copy that the hot copy pins (``copia_de_dia`` of one of its excluded days): the
    same encrypted dump and manifest, and the plain dump of that same entry (E4C4-01)."""
    name = str(pinned.get("copia"))
    manifest_sha256 = sha256_file(manifest)
    if manifest_sha256 != pinned.get("sha256_manifiesto"):
        raise Refused(f"{name}: not the day copy that the hot copy pins")
    entry = next(
        (
            e
            for e in entries
            if e.get("copia") == name
            and e.get("sha256_manifiesto") == manifest_sha256
            and e.get("sha256_cifrado") == pinned.get("sha256")
        ),
        None,
    )
    if entry is None:
        raise Refused(f"{name}: no entry of the register vouches for the pinned day copy")
    return authenticate_dump([entry], name, dump, manifest)


@dataclass(frozen=True)
class Request:
    """A request of the integral restore, as the PC publishes it (``pedido.json``)."""

    id: str
    hot: str
    globals: str
    day_copies: tuple[str, ...]
    files: dict[str, str]  # file name in its directory -> SHA-256 the PC computed
    identity: str  # the public key of the identity that decrypted, as the PC declares it
    times: dict[str, str]

    def copies(self) -> tuple[str, ...]:
        return (self.hot, self.globals, *self.day_copies)


def _text(value: Any, pattern: re.Pattern[str], what: str) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refused(f"the request has no valid {what}")
    return value


def parse_request(text: str, directory_name: str) -> Request:
    """A request, checked field by field: its own identifier, which has to be the name of
    its directory; known copy names; exactly the two files of each copy, by name, with the
    SHA-256 the PC computed; the public key; and the times of the PC."""
    try:
        data = json.loads(text)
    except ValueError:
        raise Refused("the request is not JSON") from None
    if not isinstance(data, dict) or data.get("formato") != REQUEST_FORMAT:
        raise Refused(f"the request is not {REQUEST_FORMAT}")
    request_id = _text(data.get("id"), REQUEST_ID, "identifier")
    if request_id != directory_name:
        raise Refused("the identifier of the request is not the name of its directory")
    hot = _text(data.get("caliente"), HOT, "hot copy")
    globals_ = _text(data.get("globales"), GLOBALS, "copy of the global objects")
    raw_days = data.get("copias_de_dia")
    if not isinstance(raw_days, list):
        raise Refused("the request has no list of day copies")
    day_copies = tuple(_text(d, DAY, "day copy") for d in raw_days)
    if len(set(day_copies)) != len(day_copies):
        raise Refused("a day copy is twice in the request")
    names = (hot, globals_, *day_copies)
    expected = {n + DUMP_SUFFIX for n in names} | {n + MANIFEST_SUFFIX for n in names}
    files = data.get("archivos")
    if not isinstance(files, dict) or set(files) != expected:
        raise Refused("the request does not list exactly the two files of each copy")
    for name, digest in files.items():
        _text(digest, SHA256, f"SHA-256 for {name}")
    identity = _text(data.get("identidad"), AGE_RECIPIENT, "public key")
    times = data.get("horas")
    if not isinstance(times, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in times.items()
    ):
        raise Refused("the request has no times of the PC")
    return Request(request_id, hot, globals_, day_copies, dict(files), identity, dict(times))
