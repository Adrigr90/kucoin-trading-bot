"""The upload cycle, every hour at :55 as kbot_upload (02 §13.1, point 4, E4c-2, point 3).

kbot_upload reads only the copies kbot-backup already published, which are encrypted,
and vouches for each with the register of its directory, as a restore does. Its role in
PostgreSQL reads no table: it only runs the four functions of the deletions of sealed-day
copies (``borrados``; «E4c-4b», point 7). One cycle:

1. checks that the versioning of the bucket is on, writes in its state that a listing
   starts, before the request goes out, and lists every version of the bucket, page after
   page (E4C2-02); then it finishes the intentions of deletion still without an end,
   before authorizing anything new;
2. uploads, after asking the base whether any object the copy fixes by class 1, or its own
   name, has an intention of deletion (the admission), in this order, the sealed-day
   copies the bucket lacks, the newest hot copy of the cadence, the newest global objects
   and the copies taken before an update: each object in one ``PutObject`` of a new name,
   never in parts (E4C2-01), and only when it fits in the 19 GB of the budget, versions
   kept by the lifecycle included (E4-D07);
3. reads every uploaded object again and compares its SHA-256 with the register: only
   then the copy is ``verificada_fuera`` in the state;
4. applies the retention of D25 to the verified copies, and the residual of R-E4-01 to
   the sealed-day copies (``retention``), with an index of the dependencies kept in
   /srv/kbot/subidas and rebuilt from the manifests in the bucket when it is missing: a
   sealed-day copy goes only with the intention the base authorizes, and each ``DELETE``
   is conditioned on the ETag the intention keeps;
5. writes its state, durably, with the bytes in the bucket, the requests of the last 32
   days and the moment of the last complete upload, which is the RPO against the loss of
   the server.

An installation that shares the bucket (``INSTANCE.prefix``) runs the cycle inside its ``turn``
(``turno``, 02 §7.11.5): it admits only over what the other one may have in the air, and each of
its uploads is noted before it goes out and read again before the next one.

Every request goes through the budget (E4C2-03). Above 40,000 requests in 32 days only the
essential runs: the listing, and the sealed-day copies with their reading. A failure stops
the cycle where it is: what was verified stays verified, and the next cycle goes on.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from kbot.backup import local
from kbot.core.instancia import INSTANCE
from kbot.upload import borrados, durable, retention, turno
from kbot.upload import state as upload_state
from kbot.upload.budget import BudgetExhausted, CounterUnreadable, RequestBudget
from kbot.upload.nombres import FOLDERS, copy_of, objects_of
from kbot.upload.store import (
    AlreadyExists,
    CountedStore,
    NotFound,
    PreconditionFailed,
    StoreError,
    Version,
)

BUDGET_BYTES = 19 * 10**9
# The hot copies that go to the bucket: those made at an hour of the day divisible by this,
# so those of 00:40, 06:40, 12:40 and 18:40 UTC. Owner decision of 26 Nov 2026, an
# amendment of D25: every hour does not fit in the 20 GB (tools/simular_copias.py). On the
# server the copy stays hourly (02 §13.1, point 4, E4c-2).
HOT_UPLOAD_HOURS = 6
STALE = timedelta(days=2)  # an unverified leftover of a past cycle, older than this, goes


@dataclass(frozen=True)
class LocalCopy:
    name: str
    prefix: str
    path: Path
    manifest: dict[str, Any]
    dump_sha256: str
    manifest_sha256: str

    @property
    def size(self) -> int:
        return (self.path / local.DUMP).stat().st_size + (self.path / local.MANIFEST).stat().st_size


def local_copies(backups: Path, globals_dir: Path) -> dict[str, LocalCopy]:
    """The published copies that the register of their directory vouches for."""
    found: dict[str, LocalCopy] = {}
    for directory, prefixes in (
        (backups, (local.HOT_PREFIX, local.DAY_PREFIX, local.PREVIA_PREFIX)),
        (globals_dir, (local.GLOBALS_PREFIX,)),
    ):
        if not directory.is_dir():
            continue
        for prefix in prefixes:
            for copy in local.published(directory, prefix):
                found[copy.path.name] = LocalCopy(
                    name=copy.path.name,
                    prefix=prefix,
                    path=copy.path,
                    manifest=copy.manifest,
                    dump_sha256=str(copy.manifest["volcado"]["sha256_cifrado"]),
                    manifest_sha256=local.sha256_file(copy.path / local.MANIFEST),
                )
    return found


@dataclass
class Bucket:
    """What a listing of every version says: the objects that exist now (their newest
    version is not a delete marker), and the bytes of every version that is not a marker.
    ``ambiguous`` holds the objects whose newest time is shared by several versions, none
    of them a delete marker: they exist, but nothing says which version is current."""

    current: dict[str, Version]
    used: int
    ambiguous: set[str] = field(default_factory=set)
    # Every (name, ETag) of a version that is not a delete marker, current or not.
    seen: set[tuple[str, str]] = field(default_factory=set)
    # The SHA-256 and the version of each object already read again in this cycle.
    read: dict[str, tuple[str, str | None]] = field(default_factory=dict)

    @classmethod
    def of(cls, versions: list[Version]) -> Bucket:
        """The listing does not mark the current version, so it is the newest by its time,
        and only when no other version shares that time: nothing orders two versions of the
        same time, neither their position in the listing nor their identifiers (E4C2-10).
        Such an object is never current, so no verification of it holds: with a delete
        marker in the tie it may be gone, and an upload is tried; without one it is
        ``ambiguous``, and it is read again, which decides by the version and the SHA-256
        that come back."""
        by_name: dict[str, list[Version]] = {}
        for version in versions:
            by_name.setdefault(version.name, []).append(version)
        current = {}
        ambiguous = set()
        for name, found in by_name.items():
            newest = max(v.modified for v in found)
            latest = [v for v in found if v.modified == newest]
            if len(latest) == 1 and not latest[0].delete_marker:
                current[name] = latest[0]
            elif not any(v.delete_marker for v in latest):
                ambiguous.add(name)
        seen = {(v.name, v.etag) for v in versions if not v.delete_marker and v.etag is not None}
        return cls(current, sum(v.size for v in versions if not v.delete_marker), ambiguous, seen)

    def holds_bytes(self, name: str, etag: str) -> bool:
        """Whether these very bytes may still be current: the current version with that
        ETag, or an object whose current version nothing says."""
        version = self.current.get(name)
        return (version is not None and version.etag == etag) or name in self.ambiguous

    def names(self) -> set[str]:
        """The objects that are there, whichever their current version is."""
        return self.current.keys() | self.ambiguous

    def has(self, copy: str) -> bool:
        return all(name in self.current for name in objects_of(copy))

    def bytes_to_send(self, copy: LocalCopy) -> int:
        """The bytes an upload of the copy would add: those of its objects that are
        neither current nor ambiguous, the only ones it would send (E4C2-11)."""
        dump, manifest = objects_of(copy.name)
        return sum(
            path.stat().st_size
            for name, path in (
                (dump, copy.path / local.DUMP),
                (manifest, copy.path / local.MANIFEST),
            )
            if name not in self.current and name not in self.ambiguous
        )

    def holds(self, copy: str, entry: dict[str, Any]) -> bool:
        """Whether the two objects of a copy are still the very versions that were read
        and verified (E4C2-09)."""
        dump, manifest = objects_of(copy)
        return (
            self.has(copy)
            and self.current[dump].version_id == entry.get("version_objeto")
            and self.current[manifest].version_id == entry.get("version_manifiesto")
        )


@dataclass
class Report:
    uploaded: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    not_admitted: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class Uploader:
    def __init__(
        self,
        store: CountedStore,
        *,
        deletions: borrados.Authority,
        backups: Path = local.BACKUP_DIR,
        globals_dir: Path = local.GLOBALS_DIR,
        directory: Path = upload_state.UPLOAD_DIR,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        ops: durable.FileOps = durable.REAL,
        hot_every_hours: int = HOT_UPLOAD_HOURS,
        turn: turno.Turn | None = None,  # of an installation that shares the bucket (KI4)
    ) -> None:
        self.store = store
        self.deletions = deletions
        self.budget: RequestBudget = store.budget
        self.backups = backups
        self.globals_dir = globals_dir
        self.directory = directory
        self.clock = clock
        self.ops = ops
        self.hot_every_hours = hot_every_hours
        self.turn = turn
        self.reserved = 0  # what another installation may still have in the air
        self.state: dict[str, Any] = upload_state.empty()

    # -- the state and the index, always durable --------------------------------------
    def _save(self) -> None:
        durable.write_json(self.directory / upload_state.STATE, self.state, self.ops)

    def _now(self) -> str:
        return self.clock().astimezone(UTC).isoformat()

    def _load_index(self) -> dict[str, list[dict[str, Any]]] | None:
        try:
            value = durable.read_json(self.directory / upload_state.DEPENDENCIES)
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _save_index(self, index: dict[str, list[dict[str, Any]]]) -> None:
        durable.write_json(self.directory / upload_state.DEPENDENCIES, index, self.ops)

    # -- the cycle ----------------------------------------------------------------------
    def run(self) -> Report:
        report = Report()
        path = self.directory / upload_state.STATE
        if self.turn is None:
            self.state = upload_state.load(path) or upload_state.empty()
        else:
            self.state = upload_state.load_or_new(path)
        complete = False
        if self.turn is not None:
            self.state["aplazada"] = None
        try:
            complete = self._cycle(report)
        except turno.Deferred as why:  # what is left waits for the next hour, and is no error
            self.state["aplazada"] = {"motivo": str(why), "hora": self._now()}
        except (
            BudgetExhausted,
            CounterUnreadable,
            durable.PersistenceError,
            StoreError,
            turno.TooLarge,
        ) as error:
            report.errors.append(f"{type(error).__name__}: {error}")
        finally:
            self.state["errores"] = report.errors
            try:
                self.state["peticiones"] = self.budget.used()
            except CounterUnreadable:
                self.state["peticiones"] = None
            if complete and not report.errors:
                self.state["ultimo_ciclo_sin_errores"] = self._now()
            self._recoverable_point()
            self._save()  # if even this fails, the error reaches the service and its log
        return report

    def _recoverable_point(self) -> None:
        """The RPO against the loss of the server (E4C2-06): the moment of the newest hot
        copy verified in the bucket whose sealed-day copies are verified there too, each
        with the exact identity its manifest fixes: the same objects and the same SHA-256 of
        the dump and of the manifest (E4C2-09). A cycle that uploads nothing new, or only the
        global objects, never moves it."""
        verified = self.state.get("verificadas", {})
        index = self._load_index() or {}
        hot = sorted((n for n in verified if n.startswith(local.HOT_PREFIX)), reverse=True)

        def restorable(name: str) -> bool:
            try:
                summary = retention.Summary.of_entry(name, index[name])
            except (ValueError, KeyError, TypeError):
                return False
            for dependency in summary.dependencies:
                entry = verified.get(dependency.day_copy)
                if entry is None or None in dependency.identity():
                    return False
                fixed = tuple(entry.get(k) for k in retention.IDENTITY)
                if fixed != dependency.identity():
                    return False
            return True

        point = next((name for name in hot if name in index and restorable(name)), None)
        self.state["ultima_caliente_fuera"] = point
        self.state["ultima_subida_completa"] = (
            None if point is None else retention.copy_time(point, local.HOT_PREFIX).isoformat()
        )

    def _cycle(self, report: Report) -> bool:
        namespace = self.state.get("espacio")
        if not namespace:
            namespace = self.store.namespace()
            self.state["espacio"] = namespace
            self._save()
        if not self.store.versioning_enabled(namespace):
            report.errors.append("the versioning of the bucket is not on: nothing is uploaded")
            return False
        listing = {"id": uuid.uuid4().hex, "empezado": self._now(), "terminado": None, "ok": False}
        self.state["listado"] = listing
        self._save()  # E4C2-02: the attempt is known before the request goes out
        bucket = Bucket.of(self.store.list_all(namespace))
        listing.update(terminado=self._now(), ok=True)
        verified: dict[str, dict[str, Any]] = self.state.setdefault("verificadas", {})
        for name in list(verified):
            if bucket.holds(name, verified[name]):
                verified[name]["visto"] = listing["id"]
            else:
                # It left the bucket, or another version took its place (E4C2-09): it is
                # read, and uploaded if missing, again before anything relies on it.
                del verified[name]
        self.state["ocupado"] = bucket.used
        self._save()
        # Before anything new: the intentions without an end (point 7). Without them read,
        # nothing is authorized in this run.
        may_authorize = self._finish_deletions(namespace, bucket, report)

        copies = local_copies(self.backups, self.globals_dir)
        self._forget_gone(copies)
        if self.turn is not None:
            if bucket.used > BUDGET_BYTES:  # also with nothing to upload (F5K1C-08)
                report.errors.append(f"the bucket holds {bucket.used} bytes, over the 19 GB")
            self.reserved = self.turn.reserved(bucket.names())
        saving = self.budget.saving()
        wanted = self._wanted(copies, verified, saving)
        if saving:
            report.errors.append(
                f"more than {INSTANCE.saving} requests in 32 days: only the sealed-day copies"
                " are uploaded"
            )
        if not self._settle(namespace, bucket, copies, report):
            wanted = []  # one object in the air at most, and it is still there
        for copy in wanted:
            # Only the bytes that would really go up count (E4C2-11): reading again what is
            # already there, current or ambiguous, adds nothing to the bucket.
            extra = bucket.bytes_to_send(copy)
            if extra and bucket.used + self.reserved + extra > BUDGET_BYTES:
                report.errors.append(f"{copy.name}: it does not fit in the 19 GB of the budget")
                continue
            if not self.budget.covers(4 if self.turn is None else 5):
                report.errors.append(f"{copy.name}: not enough requests left to upload it")
                break
            if self.turn is not None and (large := self.turn.too_large(copy.path)):
                report.errors.append(f"{copy.name}: {large}")
                continue
            # The admission, just before the upload and never before the whole run (E4C4-28).
            if not self._admitted(copy, report):
                continue
            if self._upload(namespace, copy, bucket, report):
                report.uploaded.append(copy.name)
            elif self.state.get("en_el_aire"):
                break  # what was sent is not what is there: nothing else goes out
        if not saving:
            self._retention(namespace, bucket, copies, report, may_authorize)
            # The index must know every retained copy, for the recoverable point and for the
            # backups: what it lacks is read from the manifests in the bucket (E4C2-09).
            self._dependencies(namespace, _retained(self.state["verificadas"]))
        self.state["ocupado"] = bucket.used
        return not saving

    def _asked(self) -> str | None:
        """The hot copy that the installation has just made and waits for, at whatever hour it
        is (02 §7.11.6, step 9). It only adds a candidate: the newest one is still the one that
        goes, so once it is in the bucket, or a later one is, the file says nothing."""
        try:
            return (self.directory / upload_state.ASKED).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None

    def _wanted(
        self, copies: dict[str, LocalCopy], verified: dict[str, Any], saving: bool
    ) -> list[LocalCopy]:
        intended = set(self.state.get("con_intencion", []))
        refused = set(self.state.get("no_admitidas", []))

        def missing(prefix: str) -> list[LocalCopy]:
            return [
                c
                for n, c in sorted(copies.items())
                if c.prefix == prefix
                and n not in verified
                and n not in refused
                and not intended & set(objects_of(n))
            ]

        def after_refused(found: list[LocalCopy]) -> list[LocalCopy]:
            """A copy that was not admitted is replaced by the next ones, never by an
            older one of its class."""
            newest = max(
                (n for n in refused if found and n.startswith(found[0].prefix)), default=""
            )
            return [c for c in found if c.name > newest]

        # A day already eligible is not uploaded again: its copy may just have left the bucket.
        eligible, _, _ = _knowledge(copies)
        wanted = [
            c
            for c in missing(local.DAY_PREFIX)
            if date.fromisoformat(c.name[len(local.DAY_PREFIX) :]) not in eligible
        ]
        if saving:
            return wanted
        uploaded_hot = [n for n in verified if n.startswith(local.HOT_PREFIX)]
        asked = self._asked()
        cadence = [
            c
            for c in after_refused(missing(local.HOT_PREFIX))
            if c.name == asked
            or retention.copy_time(c.name, local.HOT_PREFIX).hour % self.hot_every_hours == 0
        ]
        if cadence and (not uploaded_hot or cadence[-1].name > max(uploaded_hot)):
            wanted.append(cadence[-1])
        uploaded_globals = [n for n in verified if n.startswith(local.GLOBALS_PREFIX)]
        newest_globals = missing(local.GLOBALS_PREFIX)[-1:]
        if newest_globals and (
            not uploaded_globals or newest_globals[0].name > max(uploaded_globals)
        ):
            wanted += newest_globals
        wanted += after_refused(missing(local.PREVIA_PREFIX))[-retention.PREVIA :]
        return wanted

    def _upload(self, namespace: str, copy: LocalCopy, bucket: Bucket, report: Report) -> bool:
        """Uploads the two objects of a copy that the bucket lacks, reads both again, and
        records the copy as verified when their SHA-256 match. A name already in use is
        never overwritten (E4C2-01): what is there is read and compared."""
        dump_name, manifest_name = objects_of(copy.name)
        for name, path, sha256 in (
            (dump_name, copy.path / local.DUMP, copy.dump_sha256),
            (manifest_name, copy.path / local.MANIFEST, copy.manifest_sha256),
        ):
            if name in bucket.current or name in bucket.ambiguous:
                continue  # it is there: never overwritten, the reading below decides
            if self.turn is not None:
                if not self._send_noted(self.turn, namespace, name, path, sha256, bucket, report):
                    return False
                continue
            # A response lost after the upload gives 412 on the retry: the reading below
            # decides whether what is there is this copy.
            with contextlib.suppress(AlreadyExists):
                self.store.put_new(namespace, name, path)
            bucket.used += path.stat().st_size
        dump_sha256, dump_version = bucket.read.get(dump_name) or self.store.sha256(
            namespace, dump_name
        )
        manifest_bytes, manifest_version = self.store.read_bytes(namespace, manifest_name)
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        entry: dict[str, Any] = {
            "clase": FOLDERS[copy.prefix],
            "objeto": dump_name,
            "sha256": dump_sha256,
            "objeto_manifiesto": manifest_name,
            "sha256_manifiesto": manifest_sha256,
            # The versions read: another version in their place undoes the verification.
            "version_objeto": dump_version,
            "version_manifiesto": manifest_version,
            "verificada": self._now(),
            "visto": None,  # it was not in this cycle's listing (E4C2-02)
        }
        # Only a sealed-day copy made again with the same name can differ and still be the
        # same day: its partitions decide, and the copy in the bucket stays.
        differs = (dump_sha256, manifest_sha256) != (copy.dump_sha256, copy.manifest_sha256)
        if differs and (
            copy.prefix != local.DAY_PREFIX or not _same_day(manifest_bytes, dump_sha256, copy)
        ):
            report.errors.append(f"{copy.name}: the copy in the bucket differs from this one")
            return False
        if copy.prefix == local.DAY_PREFIX:
            entry["particiones"] = upload_state.partitions_digest(copy.manifest["particiones"])
        self.state["verificadas"][copy.name] = entry
        self._save()
        if copy.prefix in (local.HOT_PREFIX, local.PREVIA_PREFIX):
            index = self._load_index() or {}
            index[copy.name] = retention.summary_of(copy.manifest).entry()
            self._save_index(index)
        return True

    # -- one object in the air at most, and noted (02 §7.11.5) ----------------------------
    def _send_noted(
        self,
        turn: turno.Turn,
        namespace: str,
        name: str,
        path: Path,
        sha256: str,
        bucket: Bucket,
        report: Report,
    ) -> bool:
        """A ``PUT`` whose object is in the state, durably, before it goes out, and until it is
        read again from the bucket with its fingerprint. A copy made again with the same name is
        another possible content of the same object: the bucket keeps only the first."""
        turn.before_put(path)  # before the note: nothing is noted that will not go out
        size = path.stat().st_size
        note = self.state.get("en_el_aire") or {"objeto": name, "bytes": 0, "huellas": []}
        if note["objeto"] != name:
            raise RuntimeError(f"{name}: {note['objeto']} is still in the air")
        note = {
            "objeto": name,
            "bytes": max(size, note["bytes"]),
            "huellas": sorted({*note["huellas"], sha256}),
            "anotado": self._now(),
        }
        self.state["en_el_aire"] = note
        self._save()
        with contextlib.suppress(AlreadyExists):
            self.store.put_new(namespace, name, path)
        bucket.used += size
        return self._landed(namespace, note, bucket, report)

    def _landed(self, namespace: str, note: dict[str, Any], bucket: Bucket, report: Report) -> bool:
        """The object of the note, read from the bucket: with one of its fingerprints there is
        nothing in the air any more."""
        found, version = self.store.sha256(namespace, note["objeto"])
        if found not in note["huellas"]:
            report.errors.append(f"{note['objeto']}: what is in the bucket is not what was sent")
            return False
        bucket.read[note["objeto"]] = (found, version)
        self.state["en_el_aire"] = None
        self._save()
        return True

    def _settle(
        self, namespace: str, bucket: Bucket, copies: dict[str, LocalCopy], report: Report
    ) -> bool:
        """What was noted and not read again: read, if the listing has it, or sent again with
        the same name. Whether there is nothing in the air: until then nothing else goes out,
        and nothing lets it go by itself."""
        note = self.state.get("en_el_aire")
        if self.turn is None or note is None:
            return True
        name = str(note["objeto"])
        if name in bucket.names():
            return self._landed(namespace, note, bucket, report)
        copy = copies.get(copy_of(name) or "")
        if copy is None:
            report.errors.append(f"{name}: its upload has no known end, and its copy is gone")
            return False
        dump = name == objects_of(copy.name)[0]
        path = copy.path / (local.DUMP if dump else local.MANIFEST)
        size = max(path.stat().st_size, note["bytes"])
        if bucket.used + self.reserved + size > BUDGET_BYTES:
            report.errors.append(f"{name}: it does not fit any more in the 19 GB of the budget")
            return False
        if not self.budget.covers(2):
            report.errors.append(f"{name}: not enough requests left to send it again")
            return False
        sha256 = copy.dump_sha256 if dump else copy.manifest_sha256
        if not self._send_noted(self.turn, namespace, name, path, sha256, bucket, report):
            return False
        bucket.ambiguous.add(name)  # it is there: the upload of its copy does not send it again
        return True

    def _retention(
        self,
        namespace: str,
        bucket: Bucket,
        copies: dict[str, LocalCopy],
        report: Report,
        may_authorize: bool,
    ) -> None:
        verified: dict[str, dict[str, Any]] = self.state["verificadas"]
        hot = [
            (n, retention.copy_time(n, local.HOT_PREFIX))
            for n in verified
            if n.startswith(local.HOT_PREFIX)
        ]
        keep = retention.keep_hot(hot)
        keep |= retention.keep_last(
            (n for n in verified if n.startswith(local.PREVIA_PREFIX)), retention.PREVIA
        )
        keep |= retention.keep_last(
            (n for n in verified if n.startswith(local.GLOBALS_PREFIX)), retention.GLOBALS
        )
        gone = sorted(n for n in verified if not n.startswith(local.DAY_PREFIX) and n not in keep)
        for name in gone:
            self._delete(namespace, name, bucket, report)
        # Leftovers of an interrupted cycle that nothing verified, once they are old.
        now = self.clock()
        leftovers = {
            copy
            for name, version in bucket.current.items()
            if (copy := copy_of(name)) is not None
            and not copy.startswith(local.DAY_PREFIX)
            and copy not in verified
            and copy not in copies
            and now - version.modified > STALE
        }
        for copy in sorted(leftovers):
            self._delete(namespace, copy, bucket, report)
        if may_authorize:
            self._day_copies(namespace, bucket, copies, report)

    def _day_copies(
        self, namespace: str, bucket: Bucket, copies: dict[str, LocalCopy], report: Report
    ) -> None:
        """The residual of R-E4-01 with the authorization of the base («E4c-4b», point 7).
        A sealed-day copy *S* of a day *D* is a candidate only when *D* is eligible and the
        newest hot copy already leaves *D* out by its generation: otherwise the next hot
        copies would carry the day again. Its backups come from every copy examined: the
        retained ones in the bucket, by the index, and the published ones of the register;
        the greatest number among them is ``p_last_run`` (E4C4-29). The base decides; with
        its intention committed, *S* counts as deleted, and each ``DELETE`` goes with the
        ETag the intention keeps."""
        verified: dict[str, dict[str, Any]] = self.state["verificadas"]
        days = sorted(n for n in verified if n.startswith(local.DAY_PREFIX))
        eligible, generations, by_generation = _knowledge(copies)
        if not days or not (eligible & by_generation):
            return
        summaries = self._dependencies(namespace, _retained(verified))
        for name, copy in copies.items():
            if copy.prefix in (local.HOT_PREFIX, local.PREVIA_PREFIX):
                try:
                    summaries[name] = retention.summary_of(copy.manifest)
                except (ValueError, KeyError, TypeError) as error:
                    report.errors.append(f"{name}: its manifest says no backups ({error})")
                    return  # a copy not examined could rely on any of them
        examined = list(summaries.values())
        last_run = retention.last_run(examined)
        for name in days:
            day = date.fromisoformat(name[len(local.DAY_PREFIX) :])
            if day not in by_generation or day not in eligible:
                continue
            found = retention.backups(name, day, examined)
            if not found or not found <= generations:
                continue  # the base would refuse it: no request is spent
            objects = objects_of(name)
            identities = [
                version.etag if (version := bucket.current.get(o)) is not None else None
                for o in objects
            ]
            if any(i is None for i in identities):
                continue
            if not self.budget.covers(len(objects)):
                report.errors.append(f"{name}: not enough requests left to delete it")
                return
            try:
                intention = self.deletions.authorize(
                    day, objects, [str(i) for i in identities], sorted(found), last_run
                )
            except (psycopg.Error, ValueError) as error:
                report.errors.append(f"{name}: the base did not answer for its deletion: {error}")
                return
            if intention is None:
                continue
            # From the intention on, S counts as deleted, however the requests end.
            verified.pop(name, None)
            self._remember_intention(objects)
            self._send_deletes(namespace, objects, [str(i) for i in identities], bucket)
            report.deleted.append(name)

    def _finish_deletions(self, namespace: str, bucket: Bucket, report: Report) -> bool:
        """Every intention without an end, before anything new is authorized: the
        ``DELETE`` of each object still there with its identity, the manifest first, and
        the end once a listing shows none of them. Whether the intentions were read."""
        try:
            pending = self.deletions.pending()
        except (psycopg.Error, ValueError) as error:
            report.errors.append(f"the pending deletions could not be read: {error}")
            return False
        for intention in pending:
            self._remember_intention(intention.objects)
            for name in intention.objects:
                copy = copy_of(name)
                if copy is not None:
                    self.state["verificadas"].pop(copy, None)
            self._save()
            pairs = list(zip(intention.objects, intention.identities, strict=True))
            if any(bucket.holds_bytes(name, identity) for name, identity in pairs):
                self._send_deletes(
                    namespace, list(intention.objects), list(intention.identities), bucket
                )
                continue  # the next listing says whether they are gone
            result = "borrada" if any(pair in bucket.seen for pair in pairs) else "no_existia"
            try:
                self.deletions.end(intention.id, result)
            except (psycopg.Error, ValueError) as error:
                report.errors.append(f"intention {intention.id}: its end was not recorded: {error}")
                return False
        return True

    def _send_deletes(
        self, namespace: str, objects: list[str], identities: list[str], bucket: Bucket
    ) -> None:
        """The ``DELETE`` of each object that may still be those bytes, the manifest first,
        each conditioned on its ETag: a retry never reaches other bytes with that name."""
        pairs = sorted(
            zip(objects, identities, strict=True), key=lambda p: not p[0].endswith(local.MANIFEST)
        )
        for name, identity in pairs:
            if not bucket.holds_bytes(name, identity):
                continue
            with contextlib.suppress(NotFound, PreconditionFailed):
                self.store.delete(namespace, name, if_match=identity)
            bucket.current.pop(name, None)
            bucket.ambiguous.discard(name)

    def _remember_intention(self, objects: tuple[str, ...] | list[str]) -> None:
        """An intention is never undone: its names are never uploaded again."""
        known = set(self.state.get("con_intencion", []))
        if not set(objects) <= known:
            self.state["con_intencion"] = sorted(known | set(objects))
            self._save()

    def _admitted(self, copy: LocalCopy, report: Report) -> bool:
        """The admission (E4C4-28, fifth review): a sealed-day copy whose name has an
        intention, or a copy that fixes by class 1 an object with one, never goes up. A
        refused hot copy or copy before an update stays in ``no_admitidas``, and the next
        ones replace it. Without an answer of the base, the copy waits."""
        if copy.prefix == local.GLOBALS_PREFIX:
            return True
        if copy.prefix == local.DAY_PREFIX:
            names = set(objects_of(copy.name))
        else:
            names = set()
            for dependency in retention.dependencies_of(copy.manifest):
                names |= set(objects_of(dependency.day_copy))
                names |= {n for n in (dependency.objeto, dependency.objeto_manifiesto) if n}
        try:
            with_intention = sorted(n for n in names if self.deletions.has_intent(n))
        except (psycopg.Error, ValueError) as error:
            report.errors.append(f"{copy.name}: the base did not say whether it may go up: {error}")
            return False
        if not with_intention:
            return True
        if copy.prefix == local.DAY_PREFIX:
            self._remember_intention(with_intention)
        else:
            self.state["no_admitidas"] = sorted({*self.state.get("no_admitidas", []), copy.name})
            self._save()
            report.not_admitted.append(copy.name)
        return False

    def _forget_gone(self, copies: dict[str, LocalCopy]) -> None:
        """A refused copy that left the register no longer needs remembering."""
        refused = self.state.get("no_admitidas", [])
        kept = [n for n in refused if n in copies]
        if kept != refused:
            self.state["no_admitidas"] = kept
            self._save()

    def _dependencies(self, namespace: str, retained: set[str]) -> dict[str, retention.Summary]:
        """The index of the retained hot copies and copies before an update: their numbers,
        their class-1 dependencies and their class-2 days. Whatever it lacks, or holds in a
        form of before «E4c-4b» or E4C2-09, is read again from the manifests in the bucket."""
        index = self._load_index() or {}
        summaries: dict[str, retention.Summary] = {}
        changed = False
        for name in sorted(retained):
            try:
                summaries[name] = retention.Summary.of_entry(name, index.get(name))
            except (ValueError, KeyError, TypeError):
                content, _ = self.store.read_bytes(namespace, objects_of(name)[1])
                summaries[name] = retention.summary_of(json.loads(content))
                index[name] = summaries[name].entry()
                changed = True
        for name in set(index) - retained:
            del index[name]
            changed = True
        if changed:
            self._save_index(index)
        return summaries

    def _delete(self, namespace: str, copy: str, bucket: Bucket, report: Report) -> None:
        for name in objects_of(copy):
            if name in bucket.current:
                self.store.delete(namespace, name)
                bucket.current.pop(name)
        self.state["verificadas"].pop(copy, None)
        self._save()
        report.deleted.append(copy)


def _retained(verified: dict[str, dict[str, Any]]) -> set[str]:
    """The retained copies whose manifests can leave days out: hot and before an update."""
    return {n for n in verified if n.startswith((local.HOT_PREFIX, local.PREVIA_PREFIX))}


def _knowledge(copies: dict[str, LocalCopy]) -> tuple[set[date], set[str], set[date]]:
    """What the newest hot copy read in its snapshot: the days eligible with their external
    copy current, the generations with their external copy current, and the days it left
    out by their generation (class 2). It only spares requests: the base decides."""
    hot = sorted(n for n in copies if n.startswith(local.HOT_PREFIX))
    if not hot:
        return set(), set(), set()
    manifest = copies[hot[-1]].manifest
    knowledge = manifest.get("archivo") or {}
    try:
        eligible = {date.fromisoformat(d) for d in knowledge.get("dias_elegibles", [])}
        generations = {str(g) for g in knowledge.get("generaciones_vigentes", [])}
        by_generation = {
            date.fromisoformat(item["dia"])
            for item in manifest.get("dias_excluidos", [])
            if item.get("copia_de_dia") is None and item.get("generacion")
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return set(), set(), set()
    return eligible, generations, by_generation


def _same_day(manifest_bytes: bytes, dump_sha256: str, copy: LocalCopy) -> bool:
    """Whether the copy in the bucket is a copy of the same sealed day with the same data:
    its manifest names it, vouches for the dump that is there, and has the same
    partitions, rows and fingerprints."""
    try:
        manifest = json.loads(manifest_bytes)
        return (
            manifest["nombre"] == copy.name
            and manifest["volcado"]["sha256_cifrado"] == dump_sha256
            and upload_state.partitions_digest(manifest["particiones"])
            == upload_state.partitions_digest(copy.manifest["particiones"])
        )
    except (ValueError, KeyError, TypeError):
        return False
