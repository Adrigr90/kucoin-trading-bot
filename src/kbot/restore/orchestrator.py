"""As ``root``: the requests of the integral restore and the monthly rehearsal (02 §13.1,
point 4, E4c-4a, points 1, 2, 4 and 5).

Every run holds one lock (``candado``), so the integral restore and the rehearsal never run at
the same time and the cleaning never touches a run under way. Whoever takes the lock first
stops a restore unit that a dead holder left running and sanitizes (``recover``): holding the
lock means that no other run is under way.

A run, for a request of the PC or for the rehearsal:

1. **takes** its request durably (``pedidos.take``), or writes the state of the rehearsal;
2. **prepares,** as ``root``: its own copy of every input, without following links, checked
   on that copy (``kbot.restore.inputs``). The space admission (``admit``) goes before
   anything is written on the volume, and the floor is checked before every copy or
   decryption and every 30 seconds during them (``Guard``). What the PC uploaded, and
   ``root``'s copy of it, stay in the image of ``restauracion/``, which does not count;
3. **restores** in ``kbot-restaurar-ejecutar@<id>.service``, as ``kbot_restore``, from the
   plan that ``root`` wrote (``kbot.restore.executor``);
4. **confirms,** **cleans** and, for a request of the PC, **publishes** (``conclude``).

A request that does not validate, or whose inputs do not authenticate, ends ``rechazada``;
one without space or whose preparation fails, ``fallida``; one cut, ``cortada`` at the next
``recover``. ``root`` does not take the word of ``kbot_restore`` for what it decides itself:
the identity of the copy, the mode, and that a restore by sample is never ``completa``."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from kbot.archive import archiver
from kbot.archive.externo import ARCHIVE_ROOT
from kbot.backup import local
from kbot.core.instancia import INSTANCE
from kbot.restore import inputs, pedidos, steps
from kbot.restore.executor import PLAN, PLAN_FORMAT, REHEARSAL_ID
from kbot.restore.inputs import Refused

EXECUTE_UNIT = f"kbot-restaurar-ejecutar{INSTANCE.suffix}"
REHEARSAL_COPY_UNIT = f"kbot-ensayo-copia{INSTANCE.suffix}.service"
KEYS = Path(f"/run/kbot-ensayo{INSTANCE.suffix}")
RECIPIENTS = "destinatarios.txt"
GENERATION = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
RESTORE_STATES = frozenset({"completa", "parcial", "fallida"})
MAX_RESULT = 16 << 20
MARGIN = 20 * 10**9  # what has to stay free after the estimate (E4C4-06)
PARQUET_FACTOR = 12  # starting factors, above what was measured on 3 Dec 2026 (point 1)
DUMP_FACTOR = 15
SAMPLE_PARQUET_DAYS = 6  # by sample, at most: the two newest, the oldest with data, 3 formats
REHEARSAL_EVERY = timedelta(days=35)


class NoSpace(Exception):
    """The admission refused the run, or the free space fell under the floor."""

    def __init__(self, step: str, message: str) -> None:
        super().__init__(message)
        self.step = step


class Failed(Exception):
    """A step of the preparation failed: not an authentication, not the space."""


def _free(path: Path) -> int:
    return shutil.disk_usage(path).free


@dataclass(frozen=True)
class Server:
    paths: pedidos.Paths = field(default_factory=pedidos.Paths)
    backups: Path = local.BACKUP_DIR
    globals_dir: Path = local.GLOBALS_DIR
    rehearsal: Path = local.REHEARSAL_DIR
    archive: Path = ARCHIVE_ROOT
    keys: Path = KEYS
    floor: int = steps.FLOOR
    margin: int = MARGIN
    uploader: str = "kbot_sync"
    restorer: str = "kbot_restore"
    backup_group: str = "kbot_backup"
    free: Callable[[Path], int] = field(default=_free)


# -- ownership: root's copies are root:kbot_restore; as another user (the tests), only modes --
def _as_root() -> bool:
    return os.name != "nt" and os.geteuid() == 0


def _uid(user: str) -> int | None:
    if not _as_root():
        return None
    import pwd

    return pwd.getpwnam(user).pw_uid


def _own(path: Path, group: str, mode: int) -> None:
    # chmod follows a link: a link here, where only root writes, would hand its mode to
    # whatever it points at. kbot_sync cannot make one (its SFTP refuses links); never trusted.
    if path.is_symlink():
        raise Refused(f"{path.name}: a link where only root writes")
    if _as_root():
        import grp

        os.chown(path, 0, grp.getgrnam(group).gr_gid, follow_symlinks=False)
    if os.name != "nt":
        os.chmod(path, mode)


def _empty(directory: Path) -> list[str]:
    """Removes what is inside ``directory``, never the directory itself."""
    removed = []
    if directory.is_dir():
        for entry in sorted(directory.iterdir()):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed.append(entry.name)
    return removed


@contextlib.contextmanager
def locked(path: Path, wait: bool) -> Iterator[bool]:
    """The lock of the cluster, held while the process lives: a dead holder releases it."""
    import fcntl

    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


# -- the space (E4C4-06) -------------------------------------------------------------------
@dataclass(frozen=True)
class Estimate:
    preparacion: int  # what the preparation writes on the volume
    completa: int  # what the cluster takes, loading every excluded day
    muestra: int  # what it takes by sample


def estimate(
    dumps: int, parquet: Mapping[str, int], loaded: Sequence[str], extra: int = 0
) -> Estimate:
    """``dumps``: the plain bytes the cluster restores; ``parquet``: the bytes of every
    generation whose files the preparation copies; ``loaded``: the generations a complete
    restore loads from their Parquet; ``extra``: what else the preparation writes."""
    sizes = [parquet[g] for g in loaded if g in parquet]
    largest = sorted(sizes, reverse=True)[:SAMPLE_PARQUET_DAYS]
    return Estimate(
        preparacion=sum(parquet.values()) + extra,
        completa=PARQUET_FACTOR * sum(sizes) + DUMP_FACTOR * dumps,
        muestra=PARQUET_FACTOR * sum(largest) + DUMP_FACTOR * dumps,
    )


def admit(free: int, found: Estimate, margin: int = MARGIN) -> str | None:
    """Complete if what stays free after it is at least ``margin``; else by sample with the
    same margin; else nothing starts."""
    if free - found.preparacion - found.completa >= margin:
        return "completa"
    if free - found.preparacion - found.muestra >= margin:
        return "muestra"
    return None


class Guard:
    """The floor of the free space during the preparation: checked before every copy or
    decryption, every ``CHECK_EVERY`` MiB of a copy, and every ``interval`` seconds, when it
    also kills the decryption under way."""

    def __init__(self, server: Server, interval: float = steps.WATCH_SECONDS) -> None:
        self.volume = server.paths.restore
        self.floor = server.floor
        self.free = server.free
        self.interval = interval
        self.breached = False
        self._process: subprocess.Popen[bytes] | None = None
        self._mutex = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def _low(self) -> bool:
        return self.free(self.volume) < self.floor

    def check(self) -> None:
        if not self.breached and self._low():
            self.breached = True
        if self.breached:
            raise NoSpace("preparacion", f"the free space fell under {self.floor} bytes")

    def _watch(self) -> None:
        while not self._stop.wait(self.interval):
            if self._low():
                self.breached = True
                with self._mutex:
                    if self._process is not None:
                        self._process.kill()

    def copy(self, source: Path, target: Path, limit: int) -> str:
        self.check()
        return inputs.private_copy(source, target, limit, check=self.check)

    def run(self, command: Sequence[str]) -> None:
        self.check()
        with self._mutex:
            process = self._process = subprocess.Popen(  # noqa: S603 - fixed program, no shell
                list(command), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
        try:
            _, error = process.communicate()
        finally:
            with self._mutex:
                self._process = None
        self.check()
        if process.returncode != 0:
            message = error.decode("utf-8", "replace").strip()[-2000:]
            raise Failed(f"{Path(command[0]).name} failed ({process.returncode}): {message}")

    def __enter__(self) -> Guard:
        self.check()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


# -- what root starts outside its own process; the tests replace it -------------------------
def _tool(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise Failed(f"{name} is not installed")
    return found


def _systemctl(*arguments: str) -> int:
    return subprocess.run([_tool("systemctl"), *arguments], check=False).returncode  # noqa: S603


def _public_key(identity: Path) -> str:
    for line in identity.read_text(encoding="utf-8").splitlines():
        if line.startswith("# public key: age1"):
            return line.removeprefix("# public key: ").strip()
    raise Failed(f"{identity.name} has no public key")


class Runner:
    def restore(self, request_id: str) -> int:
        return _systemctl("start", "--wait", f"{EXECUTE_UNIT}@{request_id}.service")

    def rehearsal_copy(self) -> int:
        return _systemctl("start", "--wait", REHEARSAL_COPY_UNIT)

    def stop_orphans(self) -> None:
        """A restore or a copy of the rehearsal that a dead holder of the lock left."""
        _systemctl("stop", f"{EXECUTE_UNIT}@*.service", REHEARSAL_COPY_UNIT)

    def identities(self, directory: Path) -> tuple[Path, list[str]]:
        """Two new test identities (a copy needs two recipients); the first decrypts."""
        publics = []
        for name in ("principal", "recuperacion"):
            path = directory / f"{name}.txt"
            path.unlink(missing_ok=True)
            done = subprocess.run(  # noqa: S603
                [_tool("age-keygen"), "-o", str(path)], capture_output=True, text=True, check=False
            )
            if done.returncode != 0:
                raise Failed(f"age-keygen failed: {done.stderr.strip()}")
            if os.name != "nt":
                os.chmod(path, 0o600)
            publics.append(_public_key(path))
        return directory / "principal.txt", publics

    def decrypt(self, identity: Path, encrypted: Path, out: Path, guard: Guard) -> None:
        guard.run([_tool("age"), "--decrypt", "-i", str(identity), "-o", str(out), str(encrypted)])


# -- the preparation -------------------------------------------------------------------------
@dataclass
class Prepared:
    kind: str
    sample: bool
    hot: Path
    hot_manifest: Path
    manifest: dict[str, Any]
    globals_sql: Path | None
    day_copies: dict[str, tuple[Path, Path]]  # day -> its plain dump and its manifest
    parquet: dict[str, Path]  # generation -> root's copy of its files
    parquet_sizes: dict[str, int]
    identity: str
    admission: dict[str, Any]


def _excluded(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    found = manifest.get("dias_excluidos")
    if not isinstance(found, list) or not all(
        isinstance(e, dict) and isinstance(e.get("dia"), str) and DAY.fullmatch(e["dia"])
        for e in found
    ):
        raise Refused("the manifest has no valid list of excluded days")
    return found


def _generation_dir(server: Server, entry: Mapping[str, Any]) -> Path | None:
    generation = entry.get("generacion")
    if not (isinstance(generation, str) and GENERATION.fullmatch(generation)):
        return None
    found = server.archive / "market" / str(entry["dia"]) / f"g{generation}"
    return found if found.is_dir() and not found.is_symlink() else None


def _parquet_files(directory: Path) -> list[Path]:
    files = (directory / f"{table}.parquet" for table in archiver.TABLES)
    return [p for p in files if p.is_file() and not p.is_symlink()]


def _parquet_sizes(server: Server, manifest: Mapping[str, Any]) -> dict[str, int]:
    sizes = {}
    for entry in _excluded(manifest):
        directory = _generation_dir(server, entry)
        if directory is not None:
            sizes[entry["generacion"]] = sum(p.stat().st_size for p in _parquet_files(directory))
    return sizes


def _input_dir(server: Server, request_id: str) -> Path:
    directory = server.paths.inputs / request_id
    directory.mkdir()
    _own(directory, server.restorer, 0o750)
    return directory


def _copy_parquet(
    server: Server, manifest: Mapping[str, Any], work: Path, guard: Guard
) -> dict[str, Path]:
    """root's copy of the files of every generation that the manifest pins; ``kbot_restore``
    checks each against ``archive_files`` of the restored database before reading it."""
    copied = {}
    base = work / "parquet"
    for entry in _excluded(manifest):
        source = _generation_dir(server, entry)
        if source is None:
            continue
        if not base.exists():
            base.mkdir()
            _own(base, server.restorer, 0o750)
        target = base / entry["generacion"]
        target.mkdir()
        _own(target, server.restorer, 0o750)
        for file in _parquet_files(source):
            guard.copy(file, target / file.name, inputs.MAX_DUMP)
            _own(target / file.name, server.restorer, 0o640)
        copied[entry["generacion"]] = target
    return copied


def _read_request(directory: Path, owner: int | None) -> inputs.Request:
    """The request, read from the taken directory, where ``kbot_sync`` no longer reaches:
    only regular files of ``kbot_sync``, exactly those the request lists, and nothing
    followed through a link."""
    listed = {}
    for entry in directory.iterdir():
        status = entry.lstat()
        if not stat.S_ISREG(status.st_mode):
            raise Refused(f"{entry.name}: not a regular file")
        if owner is not None and status.st_uid != owner:
            raise Refused(f"{entry.name}: not uploaded by kbot_sync")
        listed[entry.name] = status.st_size
    if listed.get(inputs.REQUEST, inputs.MAX_REQUEST + 1) > inputs.MAX_REQUEST:
        raise Refused("no request, or one over its size limit")
    descriptor = os.open(directory / inputs.REQUEST, inputs.READ)
    try:
        raw = os.read(descriptor, inputs.MAX_REQUEST + 1)
    finally:
        os.close(descriptor)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the request is not UTF-8") from None
    request = inputs.parse_request(text, directory.name)
    if set(listed) != set(request.files) | {inputs.REQUEST}:
        raise Refused("the directory does not hold exactly the files of the request")
    return request


def _pinned(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The excluded days of a hot copy by the name of the day copy it pins (E4C4-01)."""
    pinned = {}
    for entry in _excluded(manifest):
        copy = entry.get("copia_de_dia")
        if isinstance(copy, dict) and isinstance(copy.get("copia"), str):
            pinned[copy["copia"]] = entry
    return pinned


def _prepare_request(
    server: Server, request_id: str, request: inputs.Request, directory: Path, guard: Guard
) -> Prepared:
    # root's own copies, in the image; the originals of kbot_sync go with the replacement.
    for name, declared in sorted(request.files.items()):
        original = directory / name
        copy = directory / f".{name}.root"
        limit = inputs.MAX_MANIFEST if name.endswith(inputs.MANIFEST_SUFFIX) else inputs.MAX_DUMP
        if guard.copy(original, copy, limit) != declared:
            copy.unlink()
            raise Refused(f"{name}: not the file that the request declares")
        os.replace(copy, original)
        _own(original, server.restorer, 0o640)
    (directory / inputs.REQUEST).unlink()

    def files(name: str) -> tuple[Path, Path]:
        return (
            directory / f"{name}{inputs.DUMP_SUFFIX}",
            directory / f"{name}{inputs.MANIFEST_SUFFIX}",
        )

    # The authentication (point 2), before anything runs.
    entries = local.register_entries(server.backups)
    hot, hot_manifest = files(request.hot)
    manifest = inputs.authenticate_dump(entries, request.hot, hot, hot_manifest)
    if manifest.get("clase") != "caliente":
        raise Refused(f"{request.hot}: not a hot copy")
    globals_sql, globals_manifest = files(request.globals)
    found = inputs.authenticate_dump(
        local.register_entries(server.globals_dir), request.globals, globals_sql, globals_manifest
    )
    if found.get("clase") != "globales":
        raise Refused(f"{request.globals}: not a copy of the global objects")
    pinned = _pinned(manifest)
    day_copies = {}
    for name in request.day_copies:
        entry = pinned.get(name)
        if entry is None:
            raise Refused(f"{name}: the hot copy does not pin it")
        dump, day_manifest = files(name)
        found = inputs.authenticate_day_copy(entries, entry["copia_de_dia"], dump, day_manifest)
        if found.get("dia") != entry["dia"]:
            raise Refused(f"{name}: a copy of another day")
        day_copies[entry["dia"]] = (dump, day_manifest)

    # The admission, before anything is written on the volume.
    sizes = _parquet_sizes(server, manifest)
    dumps = sum(p.stat().st_size for p in (hot, globals_sql, *(d for d, _ in day_copies.values())))
    loaded = [
        e["generacion"]
        for e in _excluded(manifest)
        if e.get("generacion") and e["dia"] not in day_copies
    ]
    found_estimate = estimate(dumps, sizes, loaded)
    free = server.free(server.paths.restore)
    mode = admit(free, found_estimate, server.margin)
    admission = {"modo": mode, "libre": free, "estimacion": asdict(found_estimate)}
    if mode is None:
        raise NoSpace("admision", f"it does not fit, not even by sample: {admission}")
    work = _input_dir(server, request_id)
    parquet = _copy_parquet(server, manifest, work, guard)
    return Prepared(
        kind="integral",
        sample=mode == "muestra",
        hot=hot,
        hot_manifest=hot_manifest,
        manifest=manifest,
        globals_sql=globals_sql,
        day_copies=day_copies,
        parquet=parquet,
        parquet_sizes=sizes,
        identity=request.identity,
        admission={**admission, "bytes_volcados": dumps},
    )


def _archive_sizes(server: Server) -> dict[str, int]:
    """The bytes of the newest generation of each archived day."""
    sizes = {}
    base = server.archive / "market"
    if base.is_dir():
        for day in sorted(p for p in base.iterdir() if p.is_dir() and DAY.fullmatch(p.name)):
            generations = [
                g for g in day.iterdir() if g.is_dir() and GENERATION.fullmatch(g.name[1:])
            ]
            if generations:
                newest = max(generations, key=lambda g: g.stat().st_mtime)
                sizes[newest.name[1:]] = sum(p.stat().st_size for p in _parquet_files(newest))
    return sizes


def _rehearsal_estimate(server: Server) -> tuple[Estimate, int]:
    """Before its copy exists: the sizes of the newest hot copy of production and of its
    largest day copy (the newest sealed day goes inside the copy of the rehearsal, and its
    own day copy beside it), and every archived generation."""
    hots = local.published(server.backups, local.HOT_PREFIX)
    day_copies = local.published(server.backups, local.DAY_PREFIX)
    hot = int(hots[-1].manifest["volcado"]["bytes_claro"]) if hots else 0
    day = max((int(c.manifest["volcado"]["bytes_claro"]) for c in day_copies), default=0)
    dumps = hot + 2 * day
    sizes = _archive_sizes(server)
    # The preparation writes the encrypted copy of the rehearsal and its plain dump too.
    return estimate(dumps, sizes, list(sizes), extra=2 * dumps), dumps


def _prepare_rehearsal(server: Server, runner: Runner, request_id: str, guard: Guard) -> Prepared:
    found_estimate, dumps = _rehearsal_estimate(server)
    free = server.free(server.paths.restore)
    mode = admit(free, found_estimate, server.margin)
    admission = {"modo": "muestra", "libre": free, "estimacion": asdict(found_estimate)}
    if mode is None:
        raise NoSpace("admision", f"the rehearsal does not fit: {admission}")
    _empty(server.rehearsal)
    _empty(server.keys)
    identity, publics = runner.identities(server.keys)
    recipients = server.keys / RECIPIENTS
    recipients.write_text("\n".join(publics) + "\n", encoding="utf-8")
    _own(recipients, server.backup_group, 0o640)
    _own(server.keys, server.backup_group, 0o750)
    guard.check()
    code = runner.rehearsal_copy()
    if code != 0:
        raise Failed(f"the copy of the rehearsal failed ({code})")
    copies = local.published(server.rehearsal, local.REHEARSAL_PREFIX)
    if not copies:
        raise Failed("no copy of the rehearsal was published")
    copy = copies[-1]
    entries = local.register_entries(server.rehearsal)
    work = _input_dir(server, request_id)
    hot, hot_manifest = work / "caliente.volcado", work / "caliente.manifiesto.json"
    guard.copy(copy.path / local.MANIFEST, hot_manifest, inputs.MAX_MANIFEST)
    runner.decrypt(identity, copy.path / local.DUMP, hot, guard)
    manifest = inputs.authenticate_dump(entries, copy.path.name, hot, hot_manifest)
    day_copies = {}
    for entry in _excluded(manifest):
        pinned = entry.get("copia_de_dia")
        name = pinned.get("copia") if isinstance(pinned, dict) else None
        if not (isinstance(name, str) and inputs.DAY.fullmatch(name)):
            continue
        source = server.rehearsal / name
        if not source.is_dir():
            continue  # a day copy of production, for the owner's keys: its Parquet brings it
        dump, day_manifest = work / f"{name}.volcado", work / f"{name}.manifiesto.json"
        guard.copy(source / local.MANIFEST, day_manifest, inputs.MAX_MANIFEST)
        runner.decrypt(identity, source / local.DUMP, dump, guard)
        found = inputs.authenticate_day_copy(entries, pinned, dump, day_manifest)  # type: ignore[arg-type]
        if found.get("dia") != entry["dia"]:
            raise Refused(f"{name}: a copy of another day")
        day_copies[entry["dia"]] = (dump, day_manifest)
    for path in work.iterdir():
        _own(path, server.restorer, 0o640)
    parquet = _copy_parquet(server, manifest, work, guard)
    return Prepared(
        kind="ensayo",
        sample=True,
        hot=hot,
        hot_manifest=hot_manifest,
        manifest=manifest,
        globals_sql=None,
        day_copies=day_copies,
        parquet=parquet,
        parquet_sizes=_parquet_sizes(server, manifest),
        identity=publics[0],
        admission={**admission, "bytes_volcados": dumps},
    )


# -- the restore, the confirmation, the cleaning --------------------------------------------
def _ended(request_id: str, kind: str, estado: str, step: str, message: str, **extra: Any) -> dict:
    return {
        "formato": steps.RESULT_FORMAT,
        "id": request_id,
        "tipo": kind,
        "estado": estado,
        "error": {"paso": step, "mensaje": message, **extra},
    }


def _write_plan(server: Server, request_id: str, prepared: Prepared) -> None:
    plan = {
        "formato": PLAN_FORMAT,
        "id": request_id,
        "tipo": prepared.kind,
        "muestra": prepared.sample,
        "caliente": {"volcado": str(prepared.hot), "manifiesto": str(prepared.hot_manifest)},
        "globales": str(prepared.globals_sql) if prepared.globals_sql else None,
        "copias_de_dia": {
            day: {"volcado": str(dump), "manifiesto": str(manifest)}
            for day, (dump, manifest) in sorted(prepared.day_copies.items())
        },
        "parquet": {g: str(p) for g, p in sorted(prepared.parquet.items())},
    }
    path = server.paths.inputs / request_id / PLAN
    pedidos.write_durably(path, plan)
    _own(path, server.restorer, 0o640)


def _restorer_result(server: Server, request_id: str) -> dict[str, Any] | None:
    """The result that ``kbot_restore`` left: a regular file of its own, never a link."""
    path = server.paths.isolated / f"{request_id}.json"
    try:
        descriptor = os.open(path, inputs.READ)
    except OSError:
        return None
    try:
        status = os.fstat(descriptor)
        owner = _uid(server.restorer)
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_RESULT:
            return None
        if owner is not None and status.st_uid != owner:
            return None
        raw = os.read(descriptor, MAX_RESULT + 1)
    finally:
        os.close(descriptor)
    try:
        found = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _copy_identity(prepared: Prepared) -> dict[str, Any]:
    manifest = prepared.manifest
    return {
        "nombre": manifest.get("nombre"),
        "sha256_claro": manifest.get("volcado", {}).get("sha256_claro"),
        "sha256_manifiesto": inputs.sha256_file(prepared.hot_manifest),
        "instantanea": manifest.get("instantanea"),
        "destinatarios": manifest.get("destinatarios"),
    }


def verdict(
    request_id: str, prepared: Prepared, result: dict[str, Any] | None, code: int
) -> dict[str, Any]:
    """What root accepts of the result of ``kbot_restore``, which ran the SQL of a dump: a
    known state, and never ``completa`` from a run by sample or from a unit that failed."""
    if result is None:
        message = f"the restore unit ended with {code} and left no result"
        return _ended(request_id, prepared.kind, "fallida", "restauracion", message)
    estado = result.get("estado")
    if estado not in RESTORE_STATES:
        return _ended(request_id, prepared.kind, "fallida", "restauracion", f"state {estado!r}")
    if estado == "completa" and (prepared.sample or code != 0):
        message = f"a result completa from a run by sample or that ended with {code}"
        return _ended(request_id, prepared.kind, "fallida", "restauracion", message)
    if estado == "completa":
        # Every excluded day of the authenticated manifest loaded, and every step well.
        reported = result.get("dias") if isinstance(result.get("dias"), dict) else {}
        missing = [
            e["dia"]
            for e in _excluded(prepared.manifest)
            if not (
                isinstance(reported.get(e["dia"]), dict)
                and reported[e["dia"]].get("estado") == "cargado"
            )
        ]
        passed = [s.get("estado") for s in result.get("pasos", []) if isinstance(s, dict)]
        if missing or passed != ["bien"] * 9 + ["no_aplica"]:
            message = f"a result completa without every day loaded ({missing}) or every step"
            return _ended(request_id, prepared.kind, "fallida", "restauracion", message)
    return result


def _restore(server: Server, runner: Runner, request_id: str, prepared: Prepared) -> dict:
    _write_plan(server, request_id, prepared)
    code = runner.restore(request_id)
    result = verdict(request_id, prepared, _restorer_result(server, request_id), code)
    loaded = result.get("parquet") if isinstance(result.get("parquet"), list) else []
    result.update(
        id=request_id,
        tipo=prepared.kind,
        modo="muestra" if prepared.sample else "completa",
        copia=_copy_identity(prepared),
        identidad=prepared.identity,
        admision={
            **prepared.admission,
            "bytes_cluster": result.get("bytes_cluster"),
            "bytes_parquet_cargado": sum(prepared.parquet_sizes.get(str(g), 0) for g in loaded),
        },
    )
    return result


def clean(server: Server, request_id: str) -> None:
    """Step 6: the inputs of the run, plain, its cluster, and what a rehearsal left."""
    pedidos.clean(server.paths, request_id)
    _empty(server.paths.isolated)
    if REHEARSAL_ID.fullmatch(request_id):
        _empty(server.rehearsal)
        _empty(server.keys)


def conclude(server: Server, request_id: str, result: dict[str, Any], publish: bool) -> None:
    """Confirm, clean, and only then publish (E4C4-04)."""
    pedidos.confirm(server.paths, request_id, result)
    clean(server, request_id)
    if publish:
        pedidos.publish(server.paths, request_id)


def recover(server: Server, runner: Runner) -> list[str]:
    """With the lock held, no run is under way: whatever a cut left goes (E4C4-04)."""
    runner.stop_orphans()
    # What is plain and belongs to no request first: a result confirmed and not yet
    # published is published by the sanitizing, which has to find nothing plain left.
    done = [f"{name}: residue of the cluster removed" for name in _empty(server.paths.isolated)]
    left = _empty(server.rehearsal) + _empty(server.keys)
    done += [f"{name}: residue of a rehearsal removed" for name in left]
    return done + pedidos.sanitize(server.paths, running=False)


# -- the three commands of root -------------------------------------------------------------
def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.lstat().st_mtime, UTC)
    except OSError:
        return None


def _start(
    request: inputs.Request | None, published: datetime | None, taken: datetime
) -> tuple[datetime, str]:
    """Where the total elapsed time starts (E4C4-07): when the PC started, as it declares it;
    without it, when the request was published; without that, when it was taken."""
    text = request.times.get("inicio") if request is not None else None
    if text:
        try:
            start = datetime.fromisoformat(text)
        except ValueError:
            start = None
        if start is not None and start.tzinfo is not None:
            return start.astimezone(UTC), "pc"
    if published is not None:
        return published, "publicacion"
    return taken, "toma"


def handle(server: Server, runner: Runner, request_id: str) -> str:
    """One request of the PC, from its taking to its publication."""
    paths = server.paths
    upload = paths.uploads / request_id
    published = _mtime(upload / inputs.REQUEST)
    try:
        if not pedidos.take(paths, request_id):
            return "an identifier already seen: removed, its state kept"
    except OSError as error:
        shutil.rmtree(upload, ignore_errors=True)
        return f"not taken ({error}): removed"
    taken = datetime.now(UTC)
    began = time.monotonic()
    directory = paths.taken / request_id
    request: inputs.Request | None = None
    prepared: Prepared | None = None
    try:
        _own(directory, server.restorer, 0o750)
        request = _read_request(directory, _uid(server.uploader))
        pedidos.set_state(paths, request_id, "preparando")
        with Guard(server) as guard:
            prepared = _prepare_request(server, request_id, request, directory, guard)
    except Refused as error:
        result = _ended(request_id, "integral", "rechazada", "autenticacion", str(error))
    except NoSpace as error:
        result = _ended(request_id, "integral", "fallida", error.step, str(error), espacio=True)
    except Exception as error:
        message = f"{type(error).__name__}: {error}"
        result = _ended(request_id, "integral", "fallida", "preparacion", message)
    preparation = time.monotonic() - began
    restoring = time.monotonic()
    if prepared is not None:
        pedidos.set_state(paths, request_id, "restaurando")
        result = _restore(server, runner, request_id, prepared)
    confirmed = datetime.now(UTC)
    start, source = _start(request, published, taken)
    result["tiempos"] = {
        "pc": dict(request.times) if request is not None else {},
        "publicado": published.isoformat() if published else None,
        "tomado": taken.isoformat(),
        "espera_segundos": round((taken - published).total_seconds(), 3) if published else None,
        "preparacion_segundos": round(preparation, 3),
        "restauracion_segundos": round(time.monotonic() - restoring, 3),
        "confirmado": confirmed.isoformat(),
        "total_segundos": round((confirmed - start).total_seconds(), 3),
        "total_desde": source,
    }
    conclude(server, request_id, result, publish=True)
    return str(result["estado"])


def serve(server: Server, runner: Runner) -> list[str]:
    """``kbot-restaurar.service``: every published request, one after the other, in the order
    of its identifier, each one once (R6)."""
    done = []
    with locked(server.paths.lock, wait=True):
        done += recover(server, runner)
        handled: set[str] = set()
        while waiting := [r for r in pedidos.pending(server.paths) if r not in handled]:
            for request_id in waiting:
                handled.add(request_id)
                try:
                    done.append(f"{request_id}: {handle(server, runner, request_id)}")
                except Exception as error:
                    shutil.rmtree(server.paths.uploads / request_id, ignore_errors=True)
                    done.append(f"{request_id}: {type(error).__name__}: {error}")
        for request_id in pedidos.pending(server.paths):  # one handled and uploaded again
            pedidos.take(server.paths, request_id)
            done.append(f"{request_id}: an identifier already seen: removed")
    return done


def _rehearsal_id(server: Server, now: datetime) -> str:
    """By the second it starts; a later second if a rehearsal already has that one."""
    stamp = now.replace(microsecond=0)
    while pedidos.state(server.paths, f"{local.REHEARSAL_PREFIX}{stamp:%Y%m%dT%H%M%SZ}"):
        stamp += timedelta(seconds=1)
    return f"{local.REHEARSAL_PREFIX}{stamp:%Y%m%dT%H%M%SZ}"


def rehearse(server: Server, runner: Runner) -> dict[str, Any]:
    """``kbot-ensayo.service``: the monthly rehearsal, by sample, with test identities."""
    began_at = datetime.now(UTC)
    began = time.monotonic()
    with locked(server.paths.lock, wait=True):
        waited = time.monotonic() - began
        recover(server, runner)
        request_id = _rehearsal_id(server, datetime.now(UTC))
        pedidos.set_state(server.paths, request_id, "preparando", tipo="ensayo")
        preparing = time.monotonic()
        prepared: Prepared | None = None
        try:
            with Guard(server) as guard:
                prepared = _prepare_rehearsal(server, runner, request_id, guard)
        except Refused as error:
            result = _ended(request_id, "ensayo", "rechazada", "autenticacion", str(error))
        except NoSpace as error:
            result = _ended(request_id, "ensayo", "fallida", error.step, str(error), espacio=True)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            result = _ended(request_id, "ensayo", "fallida", "preparacion", message)
        preparation = time.monotonic() - preparing
        restoring = time.monotonic()
        if prepared is not None:
            pedidos.set_state(server.paths, request_id, "restaurando")
            result = _restore(server, runner, request_id, prepared)
        confirmed = datetime.now(UTC)
        result["tiempos"] = {
            "inicio": began_at.isoformat(),
            "espera_segundos": round(waited, 3),
            "preparacion_segundos": round(preparation, 3),
            "restauracion_segundos": round(time.monotonic() - restoring, 3),
            "confirmado": confirmed.isoformat(),
            "total_segundos": round((confirmed - began_at).total_seconds(), 3),
            "total_desde": "inicio_del_ensayo",
        }
        conclude(server, request_id, result, publish=False)
    return result


def clean_up(server: Server, runner: Runner) -> list[str]:
    """``kbot-restaurar-limpieza.service``, at every boot and every hour: nothing while a run
    holds the lock, which cleans after itself; otherwise ``recover``."""
    with locked(server.paths.lock, wait=False) as held:
        if not held:
            return ["a run holds the lock: it cleans after itself"]
        return recover(server, runner)


def _stamp(name: str) -> datetime:
    said = datetime.strptime(name.removeprefix(local.REHEARSAL_PREFIX), "%Y%m%dT%H%M%SZ")
    return said.replace(tzinfo=UTC)


def last_rehearsal(
    server: Server,
    now: datetime | None = None,
    since: datetime | None = None,
    head: str | None = None,
) -> list[str]:
    """For ``04_verificar.sh``: the newest rehearsal ended ``parcial`` (what is expected of
    a restore by sample) less than 35 days ago. For an installation, also that it is the one that
    it has just asked for: it and the copy that it restored are of after ``since``, and that copy
    is of a base at ``head`` (F5K2-14)."""
    now = now or datetime.now(UTC)
    found = sorted(server.paths.results.glob(f"{local.REHEARSAL_PREFIX}*.json"))
    if not found:
        return ["no rehearsal has run yet"]
    newest = found[-1]
    result = json.loads(newest.read_text(encoding="utf-8"))
    problems = []
    if result.get("estado") != "parcial":
        problems.append(f"{newest.stem} ended {result.get('estado')}: {result.get('error')}")
    if now - _stamp(newest.stem) > REHEARSAL_EVERY:
        problems.append(f"{newest.stem} is older than {REHEARSAL_EVERY.days} days")
    copy = result.get("copia") or {}
    if since is not None:
        for name in (newest.stem, copy.get("nombre")):
            if name is None or _stamp(name) < since:
                problems.append(f"{newest.stem}: {name} is not of after {since.isoformat()}")
    if head is not None and copy.get("cabeza") != [head]:
        problems.append(f"{newest.stem} restored a base at {copy.get('cabeza')}, not at {head}")
    return problems
