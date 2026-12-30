"""The external disk: what kbot_archive publishes for the owner's PC, and the verification
of its receipts and challenge answers (02 §13.1, point 4, E4c-3).

``python -m kbot.archive.externo run`` runs every 15 minutes as kbot_archive, with the group
kbot_upload only in its unit (E4C3-07), so it reads the register and the manifests of the
copies and modifies none. One run:

1. publishes ``generaciones.json`` (every archived generation with its exact set of files)
   and ``procesados.json`` (what of ``recibos/`` it already processed, for the PC to delete)
   in /srv/kbot/externo/publico, which the PC sees read-only as ``desafios/``;
2. reads ``recibos/`` without following any link and only regular files of kbot_sync, of a
   bounded size and number (E4C3-04 and the design's point 1);
3. a generation receipt is valid only if its set of files is exactly the server's (E4-D01).
   The last receipt of each pair (generation, disk) is the one that counts (E4C3-01), and
   repeating it changes nothing (its residual). A valid receipt inserts ``replicado_fuera``
   and issues one challenge bound to it: an offset, a length and a nonce per file, whose
   expected answers stay in /srv/kbot/externo/privado;
4. an answer inserts ``verificado_fuera`` only for the pending challenge of its pair, bound
   to the last valid receipt, issued in an earlier run, with every SHA-256 equal;
5. the receipt of the recoverable point carries the whole manifest of a hot copy, which is
   authenticated against the register of the copies, never deleted (E4C3-08); its
   dependencies must be exactly the ones that manifest fixes (E4C3-02 and E4C3-03). It is
   the disk's current observation: a newer one replaces the point, also with an older copy
   or with none, and an older one is refused (E4C3-10);
6. at most two disks are admitted (E4C3-04); ``retirar-disco`` frees one, and what was
   refused for lack of room is looked at again (E4C3-12).

Every transition is saved before anything announces it (E4C3-09): the challenges, their
withdrawal, the observations of each disk and the acknowledgements of ``procesados.json``
are published only from the saved state, at the end of each run and again at the start of
the next one. A file of ``recibos/`` already processed and not touched since is skipped
without reading it, so the limit of reads per run always moves the queue on (E4C3-13); one
whose name starts with a dot is still being sent by the PC and is never read.

It never inserts ``elegible_para_exclusion_backup``: that comes with stage E4c-4.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import secrets
import stat
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg

from kbot.archive.archiver import Connect
from kbot.core.instancia import INSTANCE
from kbot.upload import durable

BASE = INSTANCE.data / "externo"
ARCHIVE_ROOT = INSTANCE.data / "archive"
RECEIPTS = INSTANCE.data / "sftp/recibos"
COPIES = INSTANCE.data / "backups"
REGISTER = "registro.jsonl"
FORMAT = "kbot-externo-1"
MAX_DISKS = 2
RECEIPT_LIMIT = 1 << 20  # a generation receipt or an answer
POINT_LIMIT = 4 << 20  # the receipt of the recoverable point carries a whole manifest
PER_RUN = 1000
CHALLENGE_BYTES = 4096
EXTERNAL_LOCK = 9302  # the lock of the external copy (02 §13.1, point 4, «E4c-4b», 2)
LOCK_TIMEOUT = "60s"  # of the revocations: without the lock, the run fails
HOT_PREFIX = "caliente-"
POINT_PREFIX = "recibo_punto_"  # recibo_punto_<disk>.json: one per disk, never deleted
_DISK = frozenset("0123456789abcdef")


class Rejected(Exception):
    """A receipt or an answer that does not hold: it changes nothing but its own record."""


class Ignored(Rejected):
    """Not even read: a link, a directory, a file of another owner or too big."""


class Unreadable(Exception):
    """A file of recibos/ whose bytes or identity could not be read now: nothing is recorded
    of it, and the next run tries it again (E4C3-19)."""


class Postponed(Exception):
    """A request that cannot be answered yet: it is not recorded as processed, and the next
    run looks at it again (E4C3-21)."""


class NotAdmitted(Rejected):
    """Refused only because of which disks are admitted: looked at again when that set
    changes (E4C3-12)."""


@dataclass(frozen=True)
class ServerFile:
    path: str  # relative to the archive root, as market.archive_files keeps it
    size: int
    rows: int
    sha256: str


@dataclass
class Report:
    published: bool = False
    accepted: list[str] = field(default_factory=list)
    verified: list[str] = field(default_factory=list)
    points: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)  # before the save (E4c-4b)
    recorded: list[tuple[str, bool]] = field(default_factory=list)  # the reconciliation
    complete: bool = True  # every entry read in this run (E4C4-30)
    reproved: list[str] = field(default_factory=list)  # to be proved again (E4C4-30)
    retired_without_copy: list[tuple[date, str]] = field(default_factory=list)  # E4C4-34


def empty() -> dict[str, Any]:
    return {"formato": FORMAT, "ejecucion": 0, "discos": {}, "pares": {}, "procesados": {}}


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _pair(key: object, pair: object) -> bool:
    """A pair as the verifier writes it: ``G|disk``, its booleans really booleans."""
    if not (isinstance(key, str) and key.count("|") == 1 and isinstance(pair, dict)):
        return False
    if not all(isinstance(pair.get(k), bool) for k in ("valido", "verificado")):
        return False
    if not (pair.get("recibo") is None or isinstance(pair.get("recibo"), str)):
        return False
    if "base" in pair and not _count(pair["base"]):
        return False
    challenge = pair.get("desafio")
    return challenge is None or (
        isinstance(challenge, dict)
        and isinstance(challenge.get("id"), str)
        and isinstance(challenge.get("recibo"), str)
        and _count(challenge.get("ejecucion"))
        and isinstance(challenge.get("esperadas"), list)
        and all(isinstance(h, str) for h in challenge["esperadas"])
        and isinstance(challenge.get("publico"), dict)
    )


def _optional(record: Mapping[str, Any], key: str, check: Callable[[object], bool]) -> bool:
    return key not in record or check(record[key])


def _text(value: object) -> bool:
    return isinstance(value, str)


def _text_or_none(value: object) -> bool:
    return value is None or isinstance(value, str)


def _disk_id(value: object) -> bool:
    return isinstance(value, str) and len(value) == 32 and set(value) <= _DISK


def _disk_record(key: object, record: object) -> bool:
    """An admitted disk as the verifier writes it: each field it reads, of its type."""
    if not (_disk_id(key) and isinstance(record, dict)):
        return False
    point = record.get("punto")
    return (
        _optional(record, "observacion", _count)
        and all(
            _optional(record, k, _text_or_none)
            for k in (
                "admitido",
                "ultima_visita",
                "ultima_sin_errores",
                "sha256_observacion",
                "resincronizacion",
            )
        )
        and (point is None or (isinstance(point, dict) and _text(point.get("copia"))))
    )


def _retired_record(key: object, record: object) -> bool:
    """A retired disk: its last observation and its barrier of identities."""
    if not (_disk_id(key) and isinstance(record, dict)):
        return False
    barrier = record.get("barrera", [])
    return (
        _optional(record, "observacion", _count)
        and isinstance(barrier, list)
        and all(_text(s) for s in barrier)
    )


def _processed_record(key: object, record: object) -> bool:
    """An entry of recibos/ processed: its stamp, its digest and its day."""
    return (
        _text(key)
        and isinstance(record, dict)
        and _optional(record, "sello", _text)
        and _optional(record, "sha256", _text_or_none)
        and _optional(record, "fecha", _text)
        and _optional(record, "por_discos", lambda v: isinstance(v, bool))
    )


def well_formed(value: object) -> bool:
    """Whether a loaded state can be used as evidence (E4C4-32): its marker, and the
    structure and types of what the verifier reads from it. Anything else counts as a state
    that cannot be read."""
    if not (isinstance(value, dict) and value.get("formato") == FORMAT):
        return False
    if not _count(value.get("ejecucion")):
        return False
    for key in ("discos", "pares", "procesados"):
        if not isinstance(value.get(key), dict):
            return False
    for key in ("retirados", "ilegibles"):
        if key in value and not isinstance(value[key], dict):
            return False
    disks = value["discos"]
    if not all(_disk_record(k, r) for k, r in disks.items()):
        return False
    if not all(_retired_record(k, r) for k, r in value.get("retirados", {}).items()):
        return False
    if not all(_processed_record(k, r) for k, r in value["procesados"].items()):
        return False
    if not all(_text(k) and _count(v) for k, v in value.get("ilegibles", {}).items()):
        return False
    # Each pair is of a disk admitted (E4C4-32): a pair whose disk is not there proves
    # nothing, and the state that holds one is not used as evidence.
    return all(_pair(k, p) and k.split("|")[1] in disks for k, p in value["pares"].items())


def _disk(value: object) -> str:
    if not isinstance(value, str) or len(value) != 32 or not set(value) <= _DISK:
        raise Rejected("the disk identifier is not 32 hexadecimal characters")
    return value


FS_IOC_GETVERSION = 0x80087601  # _IOR('v', 1, long): the generation of an inode (ext4)


# The answers of a file system that has no generation of inodes, always the same for it.
_NO_GENERATION = frozenset(
    {errno.ENOTTY, errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", -1)}
)
# What opening a file of recibos/ answers when it is not a regular file this service may open
# (a link, a directory, a file it may not read): its identity comes from lstat.
_NOT_OPENED = frozenset({errno.ELOOP, errno.EISDIR, errno.EACCES, errno.EPERM})


def _generation(descriptor: int) -> str:
    """The generation of the inode, which ext4 gives anew each time an inode is allocated, so
    that a new file never takes the identity of a deleted one; ``-`` where the file system
    has none. Any other error is raised: an identity is never half computed (E4C3-19)."""
    try:
        import fcntl  # only on Linux, as the server
    except ImportError:
        return "-"
    try:
        answer = fcntl.ioctl(descriptor, FS_IOC_GETVERSION, bytes(8))
    except OSError as error:
        if error.errno in _NO_GENERATION:
            return "-"
        raise
    return str(int.from_bytes(answer[:4], "little"))


def _filesystem(where: int | Path) -> str | None:
    """The identity of the file system, kept across mounts: its ``f_fsid``, which ext4
    derives from the UUID of its superblock, so that mounting the same image of recibos/ on
    another loop device does not change it. None where there is no statvfs (Windows); an
    error of the file system is raised."""
    try:
        query = os.fstatvfs if isinstance(where, int) else os.statvfs
    except AttributeError:
        return None
    return f"fs{query(where).f_fsid}"  # type: ignore[arg-type]


def _stamp(info: os.stat_result, generation: str = "-", filesystem: str | None = None) -> str:
    """The identity of a file of ``recibos/``, without any clock but as a last resort: a file
    put in place by the PC (written under a temporary name and renamed) is a new inode, with
    a new generation, even when its bytes and its time are those of an earlier one
    (E4C3-19). The file system is named by its own identity, not by the number of the
    device it is mounted on, which can change from one mount to the next. Size and time only
    tell an in-place change."""
    where = filesystem or f"dev{info.st_dev}"
    return f"{where}:{info.st_ino}:{generation}:{info.st_size}:{info.st_mtime_ns}"


def _identity(path: Path) -> str | None:
    """The stamp of whatever ``path`` is, without following a link. None only when it is
    gone; when its identity cannot be read, the error is raised, so that no caller ever
    takes "unreadable" for "gone" (E4C3-19)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        if error.errno not in _NOT_OPENED:
            raise
        try:  # a link, a directory, or a file this service may not read: its lstat
            return _stamp(os.lstat(path), "-", _filesystem(path.parent))
        except FileNotFoundError:
            return None
    try:
        return _stamp(os.fstat(descriptor), _generation(descriptor), _filesystem(descriptor))
    finally:
        os.close(descriptor)


@contextmanager
def _opened(path: Path, owner: int | None, limit: int) -> Iterator[tuple[bytes, str]]:
    """The bytes of a file of ``recibos/`` and its stamp, read without following any link,
    only if it is a regular file of ``owner`` (kbot_sync) and no bigger than ``limit``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        if error.errno not in _NOT_OPENED and not isinstance(error, FileNotFoundError):
            raise Unreadable(f"cannot be opened now: {error.strerror}") from error
        raise Ignored(f"cannot open without following links: {error.strerror}") from error
    try:
        try:
            info = os.fstat(descriptor)
        except OSError as error:
            raise Unreadable(f"cannot be read now: {error.strerror}") from error
        if not stat.S_ISREG(info.st_mode):
            raise Ignored("not a regular file")
        if owner is not None and info.st_uid != owner:
            raise Ignored("not a file of kbot_sync")
        if info.st_size > limit:
            raise Ignored(f"bigger than {limit} bytes")
        try:
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                content = handle.read(limit + 1)
            seen = _stamp(info, _generation(descriptor), _filesystem(descriptor))
        except OSError as error:
            raise Unreadable(f"cannot be read now: {error.strerror}") from error
        if len(content) > limit:
            raise Ignored(f"bigger than {limit} bytes")
        yield content, seen
    finally:
        os.close(descriptor)


def server_generations(conn: psycopg.Connection) -> dict[str, tuple[date, dict[str, ServerFile]]]:
    """Every archived generation with its exact set of files."""
    rows = conn.execute(
        "SELECT g.generation_id, g.day, f.path, f.bytes, f.row_count, f.sha256"
        " FROM market.archive_generations g"
        " JOIN market.archive_files f ON f.generation_id = g.generation_id"
        " ORDER BY g.day, g.generation_id, f.path"
    ).fetchall()
    found: dict[str, tuple[date, dict[str, ServerFile]]] = {}
    for generation, day, path, size, rows_count, sha256 in rows:
        entry = found.setdefault(str(generation), (day, {}))
        entry[1][path] = ServerFile(path, int(size), int(rows_count), str(sha256))
    return found


def generation_states(conn: psycopg.Connection) -> dict[str, set[str]]:
    states: dict[str, set[str]] = {}
    for generation, state in conn.execute(
        "SELECT generation_id, state FROM market.archive_generation_states"
    ):
        states.setdefault(str(generation), set()).add(state)
    return states


def insert_state(conn: psycopg.Connection, generation: str, state: str) -> None:
    if state not in ("replicado_fuera", "verificado_fuera"):
        raise ValueError(f"this service never inserts {state}")  # never the eligibility
    conn.execute(
        "INSERT INTO market.archive_generation_states (generation_id, state)"
        " VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (generation, state),
    )


def _last_rows(conn: psycopg.Connection) -> dict[str, tuple[bool, int]]:
    """The last row of each generation in the status: whether current, and its id."""
    return {
        str(generation): (bool(current), int(row))
        for generation, current, row in conn.execute(
            "SELECT DISTINCT ON (generation_id) generation_id, vigente, id"
            " FROM market.archive_external_status ORDER BY generation_id, id DESC"
        ).fetchall()
    }


def external_status(conn: psycopg.Connection) -> dict[str, bool]:
    """The current external copy of each generation (02 §13.1, point 4, «E4c-4b», point 2):
    its last row by id. A generation without rows is not current."""
    return {generation: current for generation, (current, _) in _last_rows(conn).items()}


def status_horizon(conn: psycopg.Connection) -> int:
    """The id of the last row of the status, 0 without rows: the evidence a run takes after
    reading it is newer than every revocation recorded so far (E4C4-30). The verifier is its
    only writer, and never runs twice at once."""
    row = conn.execute("SELECT coalesce(max(id), 0) FROM market.archive_external_status").fetchone()
    return int(row[0]) if row else 0


def retired_without_copy(conn: psycopg.Connection) -> list[tuple[date, str]]:
    """The retired days whose generation has no current external copy (point 2, «Si D ya
    estaba retirado»): their data are only in the Parquet of the server."""
    current = external_status(conn)
    return [
        (day, str(generation))
        for day, generation in conn.execute(
            "SELECT day, generation_id FROM market.archive_retirements ORDER BY day"
        ).fetchall()
        if current.get(str(generation)) is not True
    ]


def record_external(
    conn: psycopg.Connection,
    disks: Mapping[str, list[str]],
    generations: Iterable[str] = (),
    *,
    revocations_only: bool,
    evidence: Mapping[str, int] | None = None,
) -> list[tuple[str, bool]]:
    """Writes the current external copy by level, not by change: G is current if and only
    if some disk holds its pair verified and valid (``disks``).

    With ``revocations_only``, only the generations whose last row says current and that
    are left without disks get their ``false``. Otherwise every generation whose last row
    does not say what ``disks`` says gets a new row, ``true`` or ``false``, a generation
    without rows included: the seed at the installation.

    A ``true`` needs ``evidence`` (E4C4-30): for each generation, the horizon of the base
    when its newest verified and valid pair was proved (``status_horizon``). After a
    ``false``, a ``true`` is written only from evidence taken after that ``false`` was
    recorded, so a state older than a revocation, saved or not, never undoes it. Without
    ``evidence``, no ``true`` at all.

    Always in one transaction, with the lock of the external copy exclusive and a lock
    timeout of 60 s, taken before reading the last rows. A decision that needs the copy
    takes it shared, so it is either committed before or sees the revocation. A timeout
    raises, and nothing is recorded."""
    inserted: list[tuple[str, bool]] = []
    with conn.transaction():
        conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (EXTERNAL_LOCK,))
        status = _last_rows(conn)  # read after the lock
        for generation in sorted(set(generations) | set(status)):
            count = len(disks.get(generation, []))
            wanted = count > 0
            last, last_row = status.get(generation, (None, 0))
            stale = (
                last is False and evidence is not None and evidence.get(generation, 0) < last_row
            )
            if wanted and last is not True and (evidence is None or stale):
                continue  # no evidence for a true: the last row stays
            if revocations_only and not (last is True and not wanted):
                continue
            if not revocations_only and last is wanted:
                continue
            conn.execute(
                "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
                " VALUES (%s, %s, %s)",
                (generation, wanted, count),
            )
            inserted.append((generation, wanted))
    return inserted


def index(
    generations: Mapping[str, tuple[date, Mapping[str, ServerFile]]],
    verified: Mapping[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """The generations for the PC, each with the disks it is already verified with: the PC
    checks again, in each visit, the ones its disk has not verified yet."""
    verified = verified or {}
    return [
        {
            "generacion": generation,
            "dia": day.isoformat(),
            "verificada_en_discos": sorted(verified.get(generation, [])),
            "archivos": [
                {"ruta": f.path, "bytes": f.size, "filas": f.rows, "sha256": f.sha256}
                for _, f in sorted(files.items())
            ],
        }
        for generation, (day, files) in sorted(generations.items(), key=lambda g: (g[1][0], g[0]))
    ]


def register_entries(copies: Path) -> dict[str, dict[str, Any]]:
    """The entries of the register of the copies by copy name. The register is append-only
    and never deleted, so it vouches for a copy after the copy itself has gone."""
    found: dict[str, dict[str, Any]] = {}
    path = copies / REGISTER
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("copia"), str):
            found[entry["copia"]] = entry
    return found


def copy_time(name: str) -> datetime:
    return datetime.strptime(name[len(HOT_PREFIX) :], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


class Verifier:
    def __init__(
        self,
        connect: Connect,
        *,
        base: Path = BASE,
        archive_root: Path = ARCHIVE_ROOT,
        receipts: Path = RECEIPTS,
        copies: Path = COPIES,
        owner: int | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        ops: durable.FileOps = durable.REAL,
        nonce: Callable[[int], bytes] = secrets.token_bytes,
    ) -> None:
        self.connect = connect
        self.public = base / "publico"
        self.private = base / "privado"
        self.archive_root = archive_root
        self.receipts = receipts
        self.copies = copies
        self.owner = owner
        self.clock = clock
        self.ops = ops
        self.nonce = nonce
        self.state: dict[str, Any] = empty()
        self.horizon = 0  # of the evidence of this run (E4C4-30)

    # -- the private state, always durable ----------------------------------------------
    def _load(self) -> None:
        path = self.private / "estado.json"
        try:
            value = durable.read_json(path)
        except FileNotFoundError:
            value = empty()
        except (OSError, ValueError):
            value = None
        if not well_formed(value):
            self._set_aside(path)
            value = empty()
        self.state = value if isinstance(value, dict) else empty()

    def _set_aside(self, path: Path) -> None:
        """A state that cannot be read counts as empty (02 §13.1, point 4, «E4c-4b», point
        2): no generation stays current, the revocations of the run write their ``false``,
        and the PC verifies them again. Its bytes are kept apart for the diagnosis; if even
        that fails, the next save replaces it."""
        stamp = self.clock().astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        with contextlib.suppress(OSError):
            os.replace(path, path.with_name(f"estado.ilegible-{stamp}.json"))

    def _save(self) -> None:
        durable.write_json(self.private / "estado.json", self.state, self.ops)

    def _confirm(self) -> None:
        """The state as loaded is made durable, its directory entry included, before
        anything is announced from it (residual of E4C3-09): a save whose last fsync failed
        leaves the new state visible but not yet on the disk."""
        path = self.private / "estado.json"
        if not path.exists():
            return
        try:
            self.ops.fsync_file(path)
            self.ops.fsync_directory(self.private)
        except OSError as error:
            raise durable.PersistenceError(f"{path}: {error}") from error

    def _publish(self, name: str, value: Any) -> None:
        path = self.public / name
        data = (json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode()
        try:
            if path.read_bytes() == data:
                return
        except OSError:
            pass
        durable.write_json(path, value, self.ops)

    def _announce(self) -> None:
        """Publishes what the saved state says, and only that (E4C3-09): each pending
        challenge and no other, the last observation of each disk, and the acknowledgements
        the PC deletes by. Called only with the state as it is on disk."""
        pending = {
            pair["desafio"]["id"]: pair["desafio"]["publico"]
            for pair in self.state["pares"].values()
            if pair.get("desafio")
        }
        for identifier, public in sorted(pending.items()):
            self._publish(f"desafio_{identifier}.json", public)
        for path in sorted(self.public.glob("desafio_*.json")):
            if path.name[len("desafio_") : -len(".json")] not in pending:
                path.unlink(missing_ok=True)
        self._publish(
            "discos.json",
            {
                disk: {
                    "observacion": int(record.get("observacion", 0)),
                    "sha256": record.get("sha256_observacion"),
                    "resincronizacion": record.get("resincronizacion"),
                }
                for disk, record in sorted(self.state["discos"].items())
            },
        )
        self._publish(
            "procesados.json",
            {name: entry.get("sha256") for name, entry in sorted(self.state["procesados"].items())},
        )

    # -- the run --------------------------------------------------------------------------
    def run(self) -> Report:
        report = Report()
        self._load()
        with self.connect() as conn:
            # Before anything else, even before a public file is written: whatever the
            # loaded state no longer holds is revoked (E4C4-32). A state that is missing or
            # cannot be read counts as empty, so every ``true`` goes, and no failure of a
            # public write can stop it.
            report.revoked = [
                generation
                for generation, _ in record_external(
                    conn, self._verified_disks(), revocations_only=True
                )
            ]
            # The horizon of the evidence this run takes (E4C4-30): every row of the status
            # recorded so far, these revocations included.
            self.horizon = status_horizon(conn)
            self._confirm()
            self._announce()  # what an interrupted run could not publish, from the saved state
            self.state["ejecucion"] = int(self.state.get("ejecucion", 0)) + 1
            generations = server_generations(conn)
            states = generation_states(conn)
            self._publish("generaciones.json", index(generations, self._verified_disks()))
            report.published = True
            reads = PER_RUN
            # Whether every entry there is was read in this run (E4C4-30): only then does
            # the state say all the entries say, and only then may the reconciliation write
            # a ``true``.
            complete = True
            unreadable = self.state.setdefault("ilegibles", {})
            names = sorted(n for n in os.listdir(self.receipts) if not n.startswith("."))
            # (Names starting with a dot are still being sent by the PC: never read.)
            for name in names:
                if name in unreadable:
                    continue  # tried below, with what is left (E4C3-20)
                if self._unchanged(name):
                    continue  # processed and not touched since: not even read (E4C3-13)
                if reads == 0:
                    complete = False
                    break
                reads -= 1
                self._one(conn, name, generations, states, report)
            # What could not be read before is tried again only with the reads left over, the
            # longest untried first: it never stops the files that can be read, and each of
            # them gets its turn (E4C3-20).
            present = set(names)
            for name in sorted(
                (n for n in unreadable if n in present), key=lambda n: (unreadable[n], n)
            ):
                if reads == 0:
                    complete = False
                    break
                reads -= 1
                self._one(conn, name, generations, states, report)
            # Complete only if every entry listed is now processed and unchanged (E4C4-30):
            # one left unreadable, postponed, not recorded or rewritten during the run is
            # still pending, as one never reached. A refusal is recorded, so it is not.
            complete = complete and all(self._unchanged(name) for name in names)
            self._prune()
            report.reproved = self._prove_again(conn, generations)
            # The order of 02 §13.1, point 4, «E4c-4b», point 2. First the revocations,
            # committed before the state that drops them is saved: a crash never loses one,
            # and the entries stay pending until that save, so the next run processes them
            # again before any reconciliation. A lock not obtained stops the run here.
            report.revoked += [
                generation
                for generation, _ in record_external(
                    conn, self._verified_disks(), revocations_only=True
                )
                if generation not in report.revoked
            ]
            self._save()  # with it, the entries are processed
            # The index again, from the saved state: what this run verified is known at once.
            self._publish("generaciones.json", index(generations, self._verified_disks()))
            self._announce()
            # The reconciliation: every generation as the saved state says. A ``true`` only
            # with every entry read, and after a ``false`` only from evidence taken after it
            # (E4C4-30): an older state, or entries left for the next run, never undo a
            # revocation the base already has.
            report.recorded = record_external(
                conn,
                self._verified_disks(),
                generations,
                revocations_only=False,
                evidence=self._evidence() if complete else None,
            )
            report.complete = complete
            # A retired day whose generation has no current external copy: only the Parquet
            # of the server holds it (point 2). Said in every run while it lasts, also after
            # an interrupted one, and published for the PC.
            report.retired_without_copy = retired_without_copy(conn)
            self._publish(
                "avisos.json",
                {
                    "retirados_sin_copia_vigente": [
                        {"dia": day.isoformat(), "generacion": generation}
                        for day, generation in report.retired_without_copy
                    ]
                },
            )
        return report

    def _unchanged(self, name: str) -> bool:
        entry = self.state["procesados"].get(name)
        if not entry or "sello" not in entry:
            return False
        try:
            seen = _identity(self.receipts / name)
        except OSError:
            return False  # unreadable now: _one tries it, and records nothing if it fails
        return seen is None or seen == entry["sello"]  # gone since the listing: nothing to do

    def _one(
        self,
        conn: psycopg.Connection,
        name: str,
        generations: Mapping[str, tuple[date, Mapping[str, ServerFile]]],
        states: dict[str, set[str]],
        report: Report,
    ) -> None:
        path = self.receipts / name
        limit = POINT_LIMIT if name.startswith(POINT_PREFIX) else RECEIPT_LIMIT
        processed = self.state["procesados"]
        try:
            with _opened(path, self.owner, limit) as (content, seen):
                self.state.setdefault("ilegibles", {}).pop(name, None)  # read at last
                digest = hashlib.sha256(content).hexdigest()
                # Recorded by its stamp, and dispatched again even when its bytes are the
                # ones seen before (E4C3-18): what makes a repeated receipt change nothing is
                # the state of its pair, never this record, so a pair that is gone, such as
                # those of a retired disk, is rebuilt from the very same bytes.
                processed[name] = {"sha256": digest, "sello": seen, "fecha": self._today()}
                document = json.loads(content)
                if not isinstance(document, dict):
                    raise Rejected("not a JSON object")
                kind = document.get("tipo")
                if kind == "generacion":
                    self._receipt(conn, document, digest, generations, states, report, seen)
                elif kind == "respuesta":
                    self._answer(conn, document, states, report)
                elif kind == "punto":
                    self._point(document, digest, report, name)
                elif kind == "resincronizar":
                    self._resync(document, name)
                else:
                    raise Rejected(f"unknown kind {kind!r}")
        except Ignored as error:
            self.state.setdefault("ilegibles", {}).pop(name, None)
            try:  # recorded, so that it is not looked at again until it changes
                seen = _identity(path)
            except OSError:
                seen = None  # unreadable now: not recorded, tried again in the next run
            if seen is not None:
                processed[name] = {"sha256": None, "sello": seen, "fecha": self._today()}
            report.rejected.append(f"{name}: {error}")
        except NotAdmitted as error:
            processed[name]["por_discos"] = True
            report.rejected.append(f"{name}: {error}")
        except Rejected as error:
            report.rejected.append(f"{name}: {error}")
        except (ValueError, KeyError, TypeError) as error:
            report.rejected.append(f"{name}: malformed: {error}")
        except Unreadable as error:  # nothing recorded nor acknowledged; tried again later
            self.state.setdefault("ilegibles", {})[name] = self.state["ejecucion"]
            report.rejected.append(f"{name}: {error}")
        except Postponed as error:  # not processed: the next run looks at it again
            processed.pop(name, None)
            report.rejected.append(f"{name}: postponed: {error}")

    def _today(self) -> str:
        return self.clock().astimezone(UTC).date().isoformat()

    def _prune(self) -> None:
        """What was processed is remembered while its file is in ``recibos/``, and forgotten
        once it is gone (E4C3-19): a receipt left there untouched, such as one of a retired
        disk, is never read again, however long it stays. It stays bounded by the files of
        the 256 MiB of ``recibos/``."""
        present = set(os.listdir(self.receipts))
        for record in (self.state["procesados"], self.state.setdefault("ilegibles", {})):
            for name in [n for n in record if n not in present]:
                del record[name]

    def _verified_disks(self) -> dict[str, list[str]]:
        """The disks on which each generation is verified and still holds: after a failed
        receipt the PC checks that generation again in every visit, not only monthly."""
        found: dict[str, list[str]] = {}
        for key, pair in self.state["pares"].items():
            if pair.get("verificado") is True and pair.get("valido") is True:
                generation, disk = key.split("|")
                found.setdefault(generation, []).append(disk)
        return found

    def _prove_again(
        self,
        conn: psycopg.Connection,
        generations: Mapping[str, tuple[date, Mapping[str, ServerFile]]],
    ) -> list[str]:
        """A pair verified before the last revocation of its generation proves nothing after
        it (E4C4-30): its state is older than the revocation, as after a save that failed.
        It goes back to valid but not verified, with a new challenge on its last receipt, so
        the index no longer counts that disk and the PC proves it again in its next visit.
        Until then the generation stays revoked: the safe side."""
        last = _last_rows(conn)
        again: list[str] = []
        for key, pair in sorted(self.state["pares"].items()):
            if not (pair.get("verificado") is True and pair.get("valido") is True):
                continue
            generation, disk = key.split("|")
            current, row = last.get(generation, (None, 0))
            if current is not False or int(pair.get("base", 0)) >= row:
                continue
            pair["verificado"] = False
            known = generations.get(generation)
            pair["desafio"] = (
                None
                if known is None or pair.get("recibo") is None
                else self._challenge(generation, disk, pair["recibo"], known[1])
            )
            again.append(generation)
        return again

    def _evidence(self) -> dict[str, int]:
        """For each generation, the newest horizon of the base among its verified and valid
        pairs: when the receipt or the answer that proves it was processed (E4C4-30). A pair
        from before E4c-4b has none, 0."""
        found: dict[str, int] = {}
        for key, pair in self.state["pares"].items():
            if pair.get("verificado") is True and pair.get("valido") is True:
                generation = key.split("|")[0]
                found[generation] = max(found.get(generation, 0), int(pair.get("base", 0)))
        return found

    # -- disks ----------------------------------------------------------------------------
    def _admit(self, disk: str) -> dict[str, Any]:
        disks: dict[str, Any] = self.state["discos"]
        if disk not in disks:
            if len(disks) >= MAX_DISKS:
                raise NotAdmitted(f"disk {disk} not admitted: already {MAX_DISKS} disks")
            disks[disk] = {
                "admitido": self.clock().isoformat(),
                # A disk admitted again goes on from its last accepted observation, so that
                # none of its old observations counts as new.
                "observacion": int(
                    self.state.get("retirados", {}).get(disk, {}).get("observacion", 0)
                ),
                "ultima_visita": None,
                "ultima_sin_errores": None,
                "punto": None,
            }
            self._disks_changed()
        return disks[disk]

    def _disks_changed(self) -> None:
        """What was refused only because of the admitted disks is read again (E4C3-12)."""
        processed = self.state["procesados"]
        for name in [n for n, e in processed.items() if e.get("por_discos")]:
            del processed[name]

    def retire_disk(self, disk: str) -> list[str]:
        """Retires a disk; returns the generations whose external copy it revoked."""
        self._load()
        self._confirm()
        record = self.state["discos"].pop(_disk(disk), None)
        retired = self.state.setdefault("retirados", {})
        before = retired.get(disk, {})
        # Kept for good, one small entry per disk ever retired: its last accepted observation
        # (E4C3-16), and a barrier (E4C3-19): the identity of every file in recibos/ at the
        # moment of the retirement, processed or still pending, so that none of them admits
        # this disk again. Only a file put there afterwards can. It is bounded by the files
        # there were then, and an identity is never taken by a later file.
        # A file whose identity cannot be read stops the retirement here, before anything
        # is saved or published: a barrier is complete or there is none. Only a file that is
        # gone is left out. The retirement can be repeated once the reading works.
        barrier = {
            seen
            for name in os.listdir(self.receipts)
            if not name.startswith(".") and (seen := _identity(self.receipts / name)) is not None
        }
        retired[disk] = {
            "observacion": int((record or before).get("observacion", 0)),
            "barrera": sorted(barrier | set(before.get("barrera", []))),
        }
        for key in [k for k in self.state["pares"] if k.endswith(f"|{disk}")]:
            del self.state["pares"][key]
        # What was refused for lack of room is read again (E4C3-12). What lies untouched in
        # recibos/ is not: the old receipts of this very disk would admit it back. A receipt
        # sent again, even byte for byte, is read and rebuilds its pair (E4C3-18).
        self._disks_changed()
        # Its revocations, committed before the state is saved (E4c-4b, point 2): without
        # the lock, the retirement fails here and can be repeated.
        with self.connect() as conn:
            revoked = [
                generation
                for generation, _ in record_external(
                    conn, self._verified_disks(), revocations_only=True
                )
            ]
        self._save()
        self._announce()  # its challenges are withdrawn only once that is saved
        return revoked

    # -- generation receipts (E4C3-01 and its residual) ------------------------------------
    def _receipt(
        self,
        conn: psycopg.Connection,
        document: Mapping[str, Any],
        digest: str,
        generations: Mapping[str, tuple[date, Mapping[str, ServerFile]]],
        states: dict[str, set[str]],
        report: Report,
        seen: str,
    ) -> None:
        disk = _disk(document["disco"])
        generation = str(uuid.UUID(str(document["generacion"])))
        known = generations.get(generation)
        if known is None:
            raise Rejected(f"generation {generation} does not exist")
        day, files = known
        sent = {str(f["ruta"]): (int(f["bytes"]), str(f["sha256"])) for f in document["archivos"]}
        valid = document.get("dia") == day.isoformat() and sent == {
            p: (f.size, f.sha256) for p, f in files.items()
        }
        if not valid and disk not in self.state["discos"]:
            raise Rejected("an invalid receipt from a disk that is not admitted")
        retired = self.state.get("retirados", {}).get(disk, {})
        if disk not in self.state["discos"] and seen in retired.get("barrera", []):
            # Already in recibos/ when the disk was retired (E4C3-19), processed or not.
            raise Rejected(f"a receipt that was in recibos/ when disk {disk} was retired")
        self._admit(disk)
        key = f"{generation}|{disk}"
        pair = self.state["pares"].setdefault(
            key, {"recibo": None, "valido": False, "desafio": None, "verificado": False}
        )
        if pair["recibo"] == digest:
            return  # the pair is already there: repeating it changes nothing
        pair["recibo"] = digest
        if not valid:
            pair["valido"] = False
            pair["desafio"] = None  # annulled; withdrawn once that is saved
            raise Rejected(f"generation {generation}: its files are not the server's")
        pair["valido"] = True
        pair["base"] = self.horizon  # the evidence of this receipt (E4C4-30)
        if "replicado_fuera" not in states.get(generation, set()):
            insert_state(conn, generation, "replicado_fuera")
            states.setdefault(generation, set()).add("replicado_fuera")
        report.accepted.append(generation)
        if pair["verificado"]:
            return  # a later check that still holds: nothing new to prove
        pair["desafio"] = self._challenge(generation, disk, digest, files)  # replaces the old

    def _challenge(
        self, generation: str, disk: str, receipt: str, files: Mapping[str, ServerFile]
    ) -> dict[str, Any]:
        identifier = uuid.uuid4().hex
        items, expected = [], []
        for path, f in sorted(files.items()):
            length = min(CHALLENGE_BYTES, f.size)
            offset = secrets.randbelow(f.size - length + 1)
            nonce = self.nonce(32)
            with (self.archive_root / path).open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read(length)
            items.append({"ruta": path, "desde": offset, "bytes": length, "nonce": nonce.hex()})
            expected.append(hashlib.sha256(nonce + chunk).hexdigest())
        public = {"id": identifier, "generacion": generation, "disco": disk, "pruebas": items}
        return {  # published only once the state that holds it is saved (E4C3-09)
            "id": identifier,
            "recibo": receipt,
            "ejecucion": self.state["ejecucion"],
            "esperadas": expected,
            "publico": public,
        }

    # -- answers ------------------------------------------------------------------------
    def _answer(
        self,
        conn: psycopg.Connection,
        document: Mapping[str, Any],
        states: dict[str, set[str]],
        report: Report,
    ) -> None:
        disk = _disk(document["disco"])
        generation = str(uuid.UUID(str(document["generacion"])))
        pair = self.state["pares"].get(f"{generation}|{disk}")
        challenge = pair.get("desafio") if pair else None
        if not challenge or challenge["id"] != document.get("desafio"):
            raise Rejected("no such pending challenge for this generation and disk")
        if not pair["valido"] or challenge["recibo"] != pair["recibo"]:
            raise Rejected("the challenge is not bound to the last valid receipt")
        if challenge["ejecucion"] >= self.state["ejecucion"]:
            raise Rejected("answered in the same run that issued the challenge")
        if [str(h) for h in document["sha256"]] != challenge["esperadas"]:
            raise Rejected("the bytes read are not the server's")
        for state in ("replicado_fuera", "verificado_fuera"):
            if state not in states.get(generation, set()):
                insert_state(conn, generation, state)
                states.setdefault(generation, set()).add(state)
        pair["verificado"] = True
        pair["base"] = self.horizon  # the evidence of this answer (E4C4-30)
        pair["desafio"] = None  # withdrawn once that is saved
        report.verified.append(generation)

    # -- the recoverable point (E4C3-02, E4C3-03, E4C3-08, E4C3-10 and E4C3-14) --------------
    def _point(self, document: Mapping[str, Any], digest: str, report: Report, name: str) -> None:
        """The disk's observation of its recoverable point in one visit. The PC numbers its
        observations (``secuencia``), above the last one the server accepted; a newer one
        replaces the point, even with an older hot copy or with none (``copia`` null), and
        an older one is refused. Nothing of the disk changes unless it is accepted whole."""
        disk = _disk(document["disco"])
        if name != f"{POINT_PREFIX}{disk}.json":
            raise Rejected(f"the observation of disk {disk} goes in {POINT_PREFIX}{disk}.json")
        record = self.state["discos"].get(disk)
        if record is None:
            raise NotAdmitted(f"disk {disk} not admitted")
        sequence = document["secuencia"]
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
            raise Rejected("the observation has no valid sequence number")
        if sequence <= int(record.get("observacion", 0)):
            raise Rejected(
                f"an observation ({sequence}) not newer than the last accepted one"
                f" ({record.get('observacion', 0)})"
            )
        copy = document["copia"]
        point = None if copy is None else self._hot_point(str(copy), document)
        now = self.clock().isoformat()
        record["observacion"] = sequence
        record["sha256_observacion"] = digest  # the PC compares it with what it sent
        record.pop("resincronizacion", None)  # answered: a newer observation came after it
        record["punto"] = point
        record["ultima_visita"] = now
        if document.get("sin_errores") is True:
            record["ultima_sin_errores"] = now
        if point is not None:
            report.points.append(point["copia"])

    def _resync(self, document: Mapping[str, Any], name: str) -> None:
        """A request of resynchronization (residual of E4C3-16): a disk that has no reliable
        number for its next observation sends a fresh nonce, and the server answers it in
        discos.json, next to its counter, only from its saved state. The PC sends no
        observation while it waits, so that counter is the current one. A request with no
        nonce closes the previous one."""
        disk = _disk(document["disco"])
        if name != f"resincronizar_{disk}.json":
            raise Rejected(f"the request of disk {disk} goes in resincronizar_{disk}.json")
        record = self.state["discos"].get(disk)
        if record is None:
            raise NotAdmitted(f"disk {disk} not admitted")
        nonce = document["nonce"]
        if nonce is None:
            record.pop("resincronizacion", None)
            return
        if not isinstance(nonce, str) or len(nonce) != 32 or not set(nonce) <= _DISK:
            raise Rejected("the nonce is not 32 hexadecimal characters")
        # Answered only once the last observation the disk sent is settled: read and
        # processed as it stands now, or gone. Otherwise it could still be accepted after the
        # answer and raise the counter that the answer gives as current (E4C3-21).
        observation = f"{POINT_PREFIX}{disk}.json"
        if observation in self.state.get("ilegibles", {}):
            raise Postponed(f"its observation {observation} cannot be read yet")
        try:
            current = _identity(self.receipts / observation)
        except OSError as error:
            raise Postponed(f"its observation {observation} cannot be read yet") from error
        if (
            current is not None
            and self.state["procesados"].get(observation, {}).get("sello") != current
        ):
            raise Postponed(f"its observation {observation} is not processed yet")
        record["resincronizacion"] = nonce

    def _hot_point(self, name: str, document: Mapping[str, Any]) -> dict[str, str]:
        entry = register_entries(self.copies).get(name)
        manifest_bytes = base64.b64decode(str(document["manifiesto_base64"]), validate=True)
        if entry is None or not name.startswith(HOT_PREFIX):
            raise Rejected(f"{name} is not a hot copy of the register")
        if (str(document["sha256"]), str(document["sha256_manifiesto"])) != (
            entry.get("sha256_cifrado"),
            entry.get("sha256_manifiesto"),
        ):
            raise Rejected(f"{name}: its SHA-256 are not the ones of the register")
        if hashlib.sha256(manifest_bytes).hexdigest() != entry.get("sha256_manifiesto"):
            raise Rejected(f"{name}: the manifest is not the one of the register")
        manifest = json.loads(manifest_bytes)
        if manifest.get("nombre") != name:
            raise Rejected(f"{name}: the manifest names another copy")
        fixed = {
            (
                str(item["copia_de_dia"]["copia"]),
                str(item["copia_de_dia"]["sha256"]),
                str(item["copia_de_dia"]["sha256_manifiesto"]),
            )
            for item in manifest.get("dias_excluidos", [])
            if item.get("copia_de_dia") is not None
        }
        held = {
            (str(d["copia"]), str(d["sha256"]), str(d["sha256_manifiesto"]))
            for d in document.get("dependencias", [])
        }
        if held != fixed:
            raise Rejected(f"{name}: the disk does not hold exactly the dependencies it fixes")
        return {"copia": name, "hora": copy_time(name).isoformat()}


@contextmanager
def exclusive(directory: Path) -> Iterator[None]:
    """A run and a retirement never write the state at once: the second one waits (a lock
    the system releases when the process ends)."""
    import fcntl  # only on the server, which is Linux

    descriptor = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import pwd  # only on the server, which is Linux

    import structlog

    from kbot.db import conexion
    from kbot.db.roles import ARCHIVE

    log = structlog.get_logger()
    parser = argparse.ArgumentParser(description="the external disk (stage E4c-3)")
    parser.add_argument("command", choices=("run", "retirar-disco"))
    parser.add_argument("disk", nargs="?")
    arguments = parser.parse_args(argv)
    dsn = os.environ.get("KBOT_ARCHIVE_DSN", INSTANCE.dsn(ARCHIVE))

    def connect() -> psycopg.Connection:
        return conexion.connect(dsn, autocommit=True)

    verifier = Verifier(connect, owner=pwd.getpwnam("kbot_sync").pw_uid)
    if arguments.command == "retirar-disco":
        if not arguments.disk:
            parser.error("retirar-disco needs the identifier of the disk")
        try:
            with exclusive(BASE / "privado"):
                revoked = verifier.retire_disk(arguments.disk)
        except (OSError, psycopg.Error) as error:  # it can be repeated
            log.error("disk_not_retired", disk=arguments.disk, error=str(error))
            return 1
        for generation in revoked:
            log.warning("external_copy_revoked", generation=generation)
        log.info("disk_retired", disk=arguments.disk)
        return 0
    try:
        with exclusive(BASE / "privado"):
            report = verifier.run()
    except psycopg.Error as error:  # such as the lock of the external copy, not obtained
        log.error("verifier_failed", error=str(error))
        return 1
    for generation in report.revoked:
        log.warning("external_copy_revoked", generation=generation)
    for generation, current in report.recorded:
        log.info("external_copy_recorded", generation=generation, current=current)
    for generation in report.reproved:
        log.warning("external_copy_to_prove_again", generation=generation)
    if not report.complete:
        log.warning("entries_left_for_the_next_run", recorded_true="none")
    for day, generation in report.retired_without_copy:
        log.warning(
            "retired_day_without_a_current_external_copy",
            day=day.isoformat(),
            generation=generation,
        )
    for generation in report.accepted:
        log.info("receipt_accepted", generation=generation)
    for generation in report.verified:
        log.info("generation_verified_outside", generation=generation)
    for copy in report.points:
        log.info("recoverable_point", copy=copy)
    for problem in report.rejected:
        log.warning("rejected", problem=problem)
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(main())
