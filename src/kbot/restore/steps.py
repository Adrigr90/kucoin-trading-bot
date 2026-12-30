"""The ten steps of a restore in the isolated cluster, as ``kbot_restore`` (02 §13.1, point 4,
E4c-4a, point 3).

The dumps have already been copied and authenticated by ``root`` (``kbot.restore.inputs``);
the Parquet of each generation is authenticated here, against ``market.archive_files`` of
the restored database, before it is read (point 2). The result says which mode it was and
what happened to every excluded day (E4C4-02): only when every excluded day was loaded and
matched its manifest is it ``completa``; a restore by sample that went well is ``parcial``,
and a step that fails makes it ``fallida``, with the step and the error."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg

from kbot.archive import archiver
from kbot.backup import local
from kbot.db.roles import DATABASE, LOGIN_ROLES, database_of
from kbot.ops import pgcheck, privileges
from kbot.restore import days
from kbot.restore import inputs as auth
from kbot.restore.cluster import Cluster

RESULT_FORMAT = "kbot-restauracion-1"
FLOOR = 10 * 10**9  # free bytes under which the restore aborts (E4C4-06)
WATCH_SECONDS = 30


class StepFailed(Exception):
    def __init__(self, step: int | str, message: str) -> None:
        super().__init__(f"step {step}: {message}")
        self.step = step
        self.message = message


@dataclass(frozen=True)
class DayCopy:
    dump: Path  # the authenticated plain dump of the day copy
    manifest: dict[str, Any]  # its authenticated manifest


@dataclass
class Inputs:
    kind: str  # "ensayo" or "integral"
    hot: Path  # the authenticated plain dump of the hot copy
    manifest: dict[str, Any]  # its authenticated manifest
    # The expectations of the head of the hot copy (kbot.restore.politica; E4C4-31): its
    # roles.sql, its catalog of definer functions, its role matrix, its role attributes,
    # the later roles tolerated with theirs, and its login roles. By default, the current.
    roles_sql: Path
    catalog_json: Path
    allowed_grants: list[Any]
    globals_sql: Path | None = None  # the integral restore: the authenticated global objects
    day_copies: dict[date, DayCopy] = field(default_factory=dict)
    parquet: dict[str, Path] = field(default_factory=dict)  # generation -> its twelve files
    sample: bool = False
    attributes: dict[str, tuple[bool, int, list[str]]] = field(
        default_factory=lambda: dict(pgcheck.EXPECTED_ATTRIBUTES)
    )
    tolerated: dict[str, tuple[bool, int, list[str]]] = field(default_factory=dict)
    login_roles: tuple[str, ...] = LOGIN_ROLES


def database_sql(roles_sql: str) -> str:
    """The part of ``roles.sql`` that creates the database with its rights. The integral
    restore takes the roles from the copy of the global objects, which has no database, and
    the database from here, as production made it."""
    text = database_of(roles_sql)
    return text[text.index(f"CREATE DATABASE {DATABASE} ") :]


# pg_dumpall writes every membership with its grantor. Production granted its memberships as
# postgres, its bootstrap superuser (roles.sql: GRANT pg_read_all_data TO kbot_backup).
GRANTED_BY_POSTGRES = re.compile(r"^(GRANT .+) GRANTED BY postgres;$", re.MULTILINE)


def globals_for_cluster(globals_sql: str) -> str:
    """The copy of the global objects as the isolated cluster can load it.

    In production ``postgres`` is the bootstrap superuser, which holds ADMIN on every role.
    In the isolated cluster the bootstrap superuser is ``kbot_restore``, and ``postgres`` is
    an ordinary superuser created by the copy itself; PostgreSQL 16 and later refuse a
    ``GRANT ... GRANTED BY postgres`` there, because the grantor has no ADMIN option on the
    granted role (the first integral restore, 7 Dec 2026). Those memberships are granted by
    the cluster's bootstrap superuser instead, the counterpart of ``postgres``: the
    membership and its options are the same, only the recorded grantor differs. A grant
    made by any other role, and every other line, stay as they are."""
    return GRANTED_BY_POSTGRES.sub(r"\1;", globals_sql)


def isolated_role_problems(
    rows: list[tuple[Any, ...]],
    bootstrap: str,
    others: list[tuple[str, bool, bool]],
    attributes: Mapping[str, tuple[bool, int, list[str]]] = pgcheck.EXPECTED_ATTRIBUTES,
    tolerated: Mapping[str, tuple[bool, int, list[str]]] | None = None,
) -> list[str]:
    """The role policy of the isolated cluster (E4C4-05): the roles of ``roles.sql`` with
    their attributes (``pgcheck``'s own check), the bootstrap superuser of the cluster, and,
    in the integral restore, ``postgres`` as a superuser that logs in, as in production.
    ``rows`` are those of ``pgcheck.ATTRIBUTES_QUERY``; ``others`` are the roles outside
    ``kbot_%`` and ``pg_%`` as (name, superuser, login). Production keeps rejecting a
    ``kbot_restore`` role: this policy is only for the isolated cluster. ``attributes``
    and ``tolerated`` are those of the head of the hot copy (E4C4-31)."""
    problems = pgcheck.attribute_problems(
        [row for row in rows if row[0] != bootstrap], attributes, tolerated
    )
    if not any(row[0] == bootstrap for row in rows) and not any(
        name == bootstrap for name, _, _ in others
    ):
        problems.append(f"the bootstrap superuser {bootstrap} is missing")
    for name, superuser, login in others:
        if name == bootstrap:
            continue
        if name != "postgres":
            problems.append(f"unexpected role in the isolated cluster: {name}")
        elif not (superuser and login):
            problems.append("postgres has not the attributes of production")
    return problems


def choose_sample(
    excluded: list[dict[str, Any]],
    with_rows: set[date],
    formats: Mapping[str, str],
    delivered: set[date],
) -> set[date]:
    """The days a restore by sample loads (point 3): the two newest excluded days, the
    oldest with data, one of each Parquet format present, and those of the day copies that
    were delivered."""
    by_day = sorted(date.fromisoformat(e["dia"]) for e in excluded)
    chosen = set(by_day[-2:]) | (set(by_day) & delivered)
    oldest_with_rows = [d for d in by_day if d in with_rows]
    if oldest_with_rows:
        chosen.add(oldest_with_rows[0])
    seen: set[str] = set()
    for entry in sorted(excluded, key=lambda e: e["dia"], reverse=True):
        found = formats.get(str(entry.get("generacion")))
        if found is not None and found not in seen:
            seen.add(found)
            chosen.add(date.fromisoformat(entry["dia"]))
    return chosen


def _free(path: Path) -> int:
    return shutil.disk_usage(path).free


class SpaceGuard:
    """Watches the free space of the volume every ``interval`` seconds, and below ``floor``
    stops the cluster at once, so the step under way fails (E4C4-06). A breach is never only
    noted (E4C4-09): ``check`` raises once it was seen, by itself or by the watcher, so it
    stops everything before the cluster exists, before each day, and at the end of the steps,
    where ``run`` checks again once the watcher has stopped."""

    def __init__(
        self,
        cluster: Cluster,
        floor: int = FLOOR,
        interval: float = WATCH_SECONDS,
        free: Callable[[Path], int] = _free,
    ):
        self.cluster = cluster
        self.floor = floor
        self.interval = interval
        self.free = free
        self.breached = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)

    def _measure(self) -> None:
        if not self.breached and self.free(self.cluster.root) < self.floor:
            self.breached = True
            self.cluster.halt()

    def check(self) -> None:
        self._measure()
        if self.breached:
            raise StepFailed("espacio", f"the free space fell under {self.floor} bytes")

    def _watch(self) -> None:
        while not self._stop.wait(self.interval):
            self._measure()

    def __enter__(self) -> SpaceGuard:
        self.check()
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


def _psql(cluster: Cluster, dbname: str, args: list[str], stdin: bytes | None = None) -> None:
    done = subprocess.run(  # noqa: S603 - a fixed program with arguments, no shell
        [
            str(cluster.bindir / "psql"),
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            cluster.dsn(dbname),
            *args,
        ],
        input=stdin,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(done.stderr.decode("utf-8", "replace").strip()[-2000:])


def _roles(cluster: Cluster, conn_factory: Callable[[str], psycopg.Connection], i: Inputs) -> None:
    roles_text = i.roles_sql.read_text(encoding="utf-8")
    if i.globals_sql is None:
        _psql(cluster, "postgres", [], stdin=database_of(roles_text).encode("utf-8"))
    else:
        globals_text = globals_for_cluster(i.globals_sql.read_text(encoding="utf-8"))
        _psql(cluster, "postgres", [], stdin=globals_text.encode("utf-8"))
        # A copy of the global objects older than the hot copy lacks its later roles: said
        # as such, before roles.sql grants them anything (E4C4-31).
        with conn_factory("postgres") as conn:
            present = {str(row[0]) for row in conn.execute("SELECT rolname FROM pg_roles")}
        missing = sorted(i.attributes.keys() - present)
        if missing:
            raise StepFailed(
                1,
                "the copy of the global objects lacks roles of the hot copy, so it is older"
                f" than it: {', '.join(missing)}",
            )
        _psql(cluster, "postgres", [], stdin=database_sql(roles_text).encode("utf-8"))
    with conn_factory("postgres") as conn:
        problems = isolated_role_problems(
            conn.execute(pgcheck.ATTRIBUTES_QUERY).fetchall(),
            cluster.superuser,
            conn.execute(
                "SELECT rolname, rolsuper, rolcanlogin FROM pg_roles"
                " WHERE rolname NOT LIKE 'kbot\\_%' AND rolname NOT LIKE 'pg\\_%' ORDER BY 1"
            ).fetchall(),
            i.attributes,
            i.tolerated,
        )
    if problems:
        raise StepFailed(1, "; ".join(problems))


def _dump(cluster: Cluster, i: Inputs) -> None:
    done = subprocess.run(  # noqa: S603
        [
            str(cluster.bindir / "pg_restore"),
            "--exit-on-error",
            "--single-transaction",
            f"--dbname={cluster.dsn()}",
            str(i.hot),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise StepFailed(2, done.stderr.strip()[-2000:])


def _seal_sql(day: date, add: bool) -> str:
    statements = []
    for table in days.LOAD_ORDER:
        part, seal = days.partition(table, day), days.seal_name(table, day)
        action = (
            f'ADD CONSTRAINT "{seal}" CHECK (false) NOT VALID'
            if add
            else f'DROP CONSTRAINT "{seal}"'
        )
        statements.append(f'ALTER TABLE market."{part}" {action};')
    return "\n".join(statements) + "\n"


def _ordered_listing(cluster: Cluster, dump: Path) -> str:
    """The data entries of a day copy, in the order of the foreign keys."""
    listing = subprocess.run(  # noqa: S603
        [str(cluster.bindir / "pg_restore"), "--list", str(dump)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    data = []
    for line in listing.splitlines():
        if " TABLE DATA market " not in line:
            continue
        name = line.split(" TABLE DATA market ", 1)[1].split()[0]
        parent = name.rsplit("_p", 1)[0]
        if parent not in days.LOAD_ORDER:
            raise StepFailed(3, f"a day copy with data of another table: {name}")
        data.append((days.LOAD_ORDER.index(parent), line))
    if len(data) != len(days.LOAD_ORDER):
        raise StepFailed(3, f"a day copy with {len(data)} tables of data, not twelve")
    return "\n".join(line for _, line in sorted(data)) + "\n"


def _load_day_copy(cluster: Cluster, day: date, copy: DayCopy, work: Path) -> None:
    """The data of a day copy in one transaction: its seals dropped, its twelve partitions
    loaded in the order of the foreign keys, and the same seals added again."""
    listing = work / f"{day.isoformat()}.list"
    listing.write_text(_ordered_listing(cluster, copy.dump), encoding="utf-8")
    data = subprocess.run(  # noqa: S603
        [
            str(cluster.bindir / "pg_restore"),
            "--use-list",
            str(listing),
            "--file=-",
            str(copy.dump),
        ],
        capture_output=True,
        check=False,
    )
    listing.unlink()
    if data.returncode != 0:
        raise StepFailed(3, data.stderr.decode("utf-8", "replace").strip()[-2000:])
    script = _seal_sql(day, add=False).encode() + data.stdout + _seal_sql(day, add=True).encode()
    try:
        _psql(cluster, DATABASE, ["--single-transaction"], stdin=script)
    except RuntimeError as error:
        raise StepFailed(3, f"{day}: {error}") from None


def _expected(manifest: Mapping[str, Any], table: str, day: date) -> tuple[int, str]:
    entry = manifest["tablas"].get(f"market.{days.partition(table, day)}")
    if entry is None:
        raise StepFailed(3, f"the manifest has no partition {days.partition(table, day)}")
    return int(entry["filas"]), str(entry["huella"])


def _check_parquet(files: Path, generation: str, conn: psycopg.Connection) -> dict[str, Path]:
    """The twelve files of a generation, each checked against ``archive_files`` of the
    restored database before it is read (point 2)."""
    expected = conn.execute(
        "SELECT table_name, sha256, bytes FROM market.archive_files WHERE generation_id = %s",
        (generation,),
    ).fetchall()
    if sorted(name for name, _, _ in expected) != sorted(archiver.TABLES):
        raise StepFailed(3, f"generation {generation}: not twelve files in archive_files")
    checked = {}
    for name, sha256, size in expected:
        path = files / f"{name}.parquet"
        if not path.is_file() or path.stat().st_size != size or auth.sha256_file(path) != sha256:
            raise StepFailed(3, f"generation {generation}: {name} is not the archived file")
        checked[name] = path
    return checked


def _days(
    cluster: Cluster, conn: psycopg.Connection, i: Inputs, work: Path, guard: SpaceGuard
) -> dict[str, dict[str, Any]]:
    excluded = list(i.manifest.get("dias_excluidos", []))
    formats = dict(
        conn.execute("SELECT generation_id::text, format_version FROM market.archive_generations")
    )
    with_rows = {
        date.fromisoformat(e["dia"])
        for e in excluded
        if any(_expected(i.manifest, t, date.fromisoformat(e["dia"]))[0] for t in days.LOAD_ORDER)
    }
    chosen = (
        choose_sample(excluded, with_rows, formats, set(i.day_copies))
        if i.sample
        else {date.fromisoformat(e["dia"]) for e in excluded}
    )
    report: dict[str, dict[str, Any]] = {}
    for entry in sorted(excluded, key=lambda e: e["dia"]):
        day = date.fromisoformat(entry["dia"])
        generation = entry.get("generacion")
        state: dict[str, Any] = {
            "generacion": generation,
            "formato": formats.get(str(generation)) if generation else None,
        }
        checked = (
            _check_parquet(i.parquet[generation], generation, conn)
            if generation and generation in i.parquet
            else None
        )
        if day not in chosen or (day not in i.day_copies and checked is None):
            state["estado"] = "solo_archivos" if checked is not None else "sin_comprobar"
            report[day.isoformat()] = state
            continue
        guard.check()
        if day in i.day_copies:
            _load_day_copy(cluster, day, i.day_copies[day], work)
            state["fuente"] = "copia_de_dia"
        else:
            with conn.transaction():
                days.load_from_parquet(conn, day, checked or {})
            state["fuente"] = "parquet"
        for table in days.LOAD_ORDER:
            found = days.fingerprint(conn, table, day)
            if (found.rows, found.fingerprint) != _expected(i.manifest, table, day):
                raise StepFailed(3, f"{found.partition} does not match the manifest")
        state["estado"] = "cargado"
        report[day.isoformat()] = state
    # A retired day (E4C4-21): nothing of it is restored. Step 6 checks that the base has
    # exactly these retirements and none of their partitions; it never counts as cargado.
    for day, generation in _retired(i.manifest).items():
        if day in report:
            raise StepFailed(3, f"{day} is both left out and retired in the manifest")
        report[day] = {"generacion": generation, "formato": formats.get(generation)}
        report[day]["estado"] = "retirado"
    return report


def _retired(manifest: Mapping[str, Any]) -> dict[str, str]:
    """The retired days of a manifest with their generations (``dias_retirados``)."""
    found = manifest.get("dias_retirados", [])
    if not isinstance(found, list):
        raise StepFailed(3, "dias_retirados is not a list")
    retired: dict[str, str] = {}
    for entry in found:
        if not isinstance(entry, dict) or not isinstance(entry.get("generacion"), str):
            raise StepFailed(3, f"not a retired day: {entry!r}")
        retired[date.fromisoformat(str(entry["dia"])).isoformat()] = entry["generacion"]
    return retired


def _relations(conn: psycopg.Connection) -> list[tuple[str, str, str | None]]:
    """Every table of the schemas that a copy reads, with its parent, as the copy lists them
    (``local.table_fingerprints``)."""
    return conn.execute(
        local._over_user_schemas(
            "SELECT n.nspname, c.relname, p.relname FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " LEFT JOIN pg_catalog.pg_inherits h ON h.inhrelid = c.oid"
            " LEFT JOIN pg_catalog.pg_class p ON p.oid = h.inhparent"
            " WHERE {schemas} AND c.relkind = 'r'"
        )
    ).fetchall()


def _included(conn: psycopg.Connection, manifest: Mapping[str, Any]) -> None:
    """Step 5: every table the dump carried has the rows and fingerprint of its manifest,
    read as the copy read it (a daily partition with ``archiver.day_fingerprint``)."""
    relations = {f"{s}.{n}": parent for s, n, parent in _relations(conn)}
    for qualified, entry in manifest["tablas"].items():
        if entry.get("modo") != "incluido":
            continue
        if qualified not in relations:
            raise StepFailed(5, f"{qualified} is in the manifest but not restored")
        schema, name = qualified.split(".", 1)
        parent = relations[qualified]
        # Both read with a server cursor, which needs a transaction block.
        with conn.transaction():
            if schema == "market" and parent in archiver.TABLES and name.startswith(f"{parent}_p"):
                day = datetime.strptime(name[len(parent) + 2 :], "%Y%m%d").date()
                found = archiver.day_fingerprint(conn, archiver.describe(conn, parent), day)
            else:
                found = local._relation_fingerprint(conn, schema, name)
        if (found.rows, found.hexdigest()) != (int(entry["filas"]), entry["huella"]):
            raise StepFailed(5, f"{qualified} does not match the manifest")


def _reconcile(
    conn: psycopg.Connection, manifest: Mapping[str, Any], report: Mapping[str, Any]
) -> None:
    """Step 6: the archive records restored agree with the manifest and with what was
    loaded."""
    sealed = [
        row[0].isoformat()
        for row in conn.execute("SELECT day FROM market.archive_seals ORDER BY 1")
    ]
    if sealed != sorted(manifest.get("dias_sellados", [])):
        raise StepFailed(6, "archive_seals are not the sealed days of the manifest")
    retirements = {
        row[0].isoformat(): str(row[1])
        for row in conn.execute("SELECT day, generation_id FROM market.archive_retirements")
    }
    if retirements != _retired(manifest):
        raise StepFailed(6, "archive_retirements are not the retired days of the manifest")
    for day in retirements:
        for table in days.LOAD_ORDER:
            name = days.partition(table, date.fromisoformat(day))
            row = conn.execute("SELECT to_regclass(%s)", (f"market.{name}",)).fetchone()
            if row is not None and row[0] is not None:
                raise StepFailed(6, f"market.{name} exists, but {day} is retired")
    for day, state in report.items():
        generation = state.get("generacion")
        if not generation:
            continue
        row = conn.execute(
            "SELECT day FROM market.archive_generations WHERE generation_id = %s", (generation,)
        ).fetchone()
        if row is None or row[0].isoformat() != day:
            raise StepFailed(6, f"generation {generation} is not of {day}")
        if state.get("fuente") == "copia_de_dia":
            files = dict(
                (name, (rows, fingerprint))
                for name, rows, fingerprint in conn.execute(
                    "SELECT table_name, row_count, fingerprint FROM market.archive_files"
                    " WHERE generation_id = %s",
                    (generation,),
                ).fetchall()
            )
            for table in days.LOAD_ORDER:
                found = days.fingerprint(conn, table, date.fromisoformat(day))
                if files.get(table) != (found.rows, found.fingerprint):
                    raise StepFailed(6, f"{found.partition} differs from its generation")


def _permissions(conn: psycopg.Connection, i: Inputs, bootstrap: str) -> None:
    problems = privileges.problems(conn, i.allowed_grants, i.login_roles)
    problems += pgcheck.catalog_problems(
        pgcheck.live_catalog(conn), json.loads(i.catalog_json.read_text(encoding="utf-8"))
    )
    problems += isolated_role_problems(
        conn.execute(pgcheck.ATTRIBUTES_QUERY).fetchall(),
        bootstrap,
        conn.execute(
            "SELECT rolname, rolsuper, rolcanlogin FROM pg_roles"
            " WHERE rolname NOT LIKE 'kbot\\_%' AND rolname NOT LIKE 'pg\\_%' ORDER BY 1"
        ).fetchall(),
        i.attributes,
        i.tolerated,
    )
    if problems:
        raise StepFailed(7, "; ".join(problems))


@contextmanager
def _step(result: dict[str, Any], number: int, name: str) -> Iterator[None]:
    started = time.monotonic()
    entry = {"paso": number, "nombre": name}
    try:
        yield
    except StepFailed:
        entry.update(estado="fallido", segundos=round(time.monotonic() - started, 3))
        result["pasos"].append(entry)
        raise
    except Exception as error:  # any other failure of the step, with its message
        entry.update(estado="fallido", segundos=round(time.monotonic() - started, 3))
        result["pasos"].append(entry)
        raise StepFailed(number, f"{type(error).__name__}: {error}") from error
    entry.update(estado="bien", segundos=round(time.monotonic() - started, 3))
    result["pasos"].append(entry)


def run(
    cluster: Cluster,
    i: Inputs,
    work: Path,
    floor: int = FLOOR,
    free: Callable[[Path], int] = _free,
) -> dict[str, Any]:
    """The ten steps, from a new cluster. It stops the cluster at the end but does not remove
    it: that is ``root``'s cleaning, after the confirmation (E4C4-04). The free space under the
    floor, seen at any moment, makes it ``fallida`` (E4C4-09)."""
    manifest = i.manifest
    result: dict[str, Any] = {
        "formato": RESULT_FORMAT,
        "tipo": i.kind,
        "modo": "muestra" if i.sample else "completa",
        "copia": {
            "nombre": manifest.get("nombre"),
            "sha256_claro": manifest.get("volcado", {}).get("sha256_claro"),
            "instantanea": manifest.get("instantanea"),
            "cabeza": manifest.get("versiones", {}).get("alembic"),
            "destinatarios": manifest.get("destinatarios"),
        },
        "pasos": [],
        "dias": {},
        "empezo": datetime.now(UTC).isoformat(),
    }
    started = time.monotonic()

    def connect(dbname: str) -> psycopg.Connection:
        return psycopg.connect(cluster.dsn(dbname), autocommit=True)

    guard = SpaceGuard(cluster, floor, free=free)
    try:
        with guard:  # under the floor already: nothing is created (E4C4-09)
            with _step(result, 0, "cluster"):
                cluster.create()
            with _step(result, 1, "roles"):
                _roles(cluster, connect, i)
            with _step(result, 2, "volcado"):
                _dump(cluster, i)
            with connect(DATABASE) as conn:
                with _step(result, 3, "dias"):
                    result["dias"] = _days(cluster, conn, i, work, guard)
                with _step(result, 4, "catalogo"):
                    if manifest.get("formato_catalogo") != local.CATALOG_FORMAT:
                        raise StepFailed(
                            4, "a copy made before E4c-4a: its catalog cannot be compared"
                        )
                    if local.catalog_fingerprint(conn) != manifest.get("catalogo"):
                        raise StepFailed(4, "the catalog is not the one of the manifest")
                with _step(result, 5, "huellas"):
                    _included(conn, manifest)
                with _step(result, 6, "conciliacion"):
                    _reconcile(conn, manifest, result["dias"])
                with _step(result, 7, "permisos"):
                    _permissions(conn, i, cluster.superuser)
                with _step(result, 8, "parquet"):
                    result["parquet"] = sorted(
                        {
                            s["generacion"]
                            for s in result["dias"].values()
                            if s.get("fuente") == "parquet"
                        }
                    )
            result["pasos"].append({"paso": 9, "nombre": "servicios", "estado": "no_aplica"})
            guard.check()  # what the watcher saw during the last steps counts too
        guard.check()  # and what it saw before it stopped
        complete = all(s.get("estado") in ("cargado", "retirado") for s in result["dias"].values())
        result["estado"] = "completa" if complete and not i.sample else "parcial"
    except StepFailed as error:
        result["estado"] = "fallida"
        result["error"] = {"paso": error.step, "mensaje": error.message}
        if guard.breached:
            result["error"]["espacio"] = True
    finally:
        result["segundos"] = round(time.monotonic() - started, 3)  # step 10
        result["termino"] = datetime.now(UTC).isoformat()
        if cluster.data.exists():
            result["bytes_cluster"] = cluster.size()
        cluster.stop_quietly()
    return result
