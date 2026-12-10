"""The copies and the deletions of the day copies in the database (02 §13.1, point 4,
E4c-4b, point 7; migration 0005).

A hot or pre-update copy is noted when it begins and when it ends; deleting a day copy S
is an intention, authorized in the same transaction, with the exact identity of each
object, that a later run ends. kbot_upload executes only the four functions of the
deletions and reads no table; kbot_backup also begins and ends its copies.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg import errors

from kbot.backup import local
from kbot.db.roles import DATABASE
from kbot.upload import borrados
from tests.unit.upload.support import START, hot_name, publish
from tools.grant_policy import BACKUP_EXECUTABLE, UPLOAD_EXECUTABLE

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]

COPY_TABLES = ("backup_run_ends", "backup_runs", "day_copy_deletion_ends", "day_copy_deletions")


@pytest.fixture
def clean(admin: psycopg.Connection) -> Iterator[None]:
    """The copies and intentions start empty in each test: only the functions write them,
    and the administrator empties them around the test."""

    def empty() -> None:
        for table in COPY_TABLES:
            admin.execute(f"DELETE FROM market.{table}")

    empty()
    yield
    empty()


def eligible(connect: Connect, partitions: Partitions, day: date) -> uuid.UUID:
    """A sealed empty day with a generation verificado_fuera, current and eligible."""
    partitions(day, day)
    generation = uuid.uuid4()
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (day,))
        archive.execute(
            "INSERT INTO market.archive_generations (generation_id, day, schema_version,"
            " format_version, snapshot_at) VALUES (%s, %s, '0003', '1', now())",
            (generation, day),
        )
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera')",
            (generation,),
        )
        current(archive, generation, True)
        made = archive.execute(
            "SELECT market.make_eligible(%s, 'resultado.json', %s)", (generation, "e" * 64)
        )
        assert made.fetchone() == (1,)
    return generation


def current(archive: psycopg.Connection, generation: uuid.UUID, vigente: bool) -> None:
    archive.execute(
        "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
        " VALUES (%s, %s, %s)",
        (generation, vigente, 1 if vigente else 0),
    )


def begin(conn: psycopg.Connection, name: str = "caliente-1") -> int:
    row = conn.execute("SELECT market.begin_backup_copy(%s)", (name,)).fetchone()
    assert row is not None
    return int(row[0])


def end(conn: psycopg.Connection, run: int, state: str, objects: list[str]) -> str:
    row = conn.execute("SELECT market.end_backup_copy(%s, %s, %s)", (run, state, objects))
    found = row.fetchone()
    assert found is not None
    return str(found[0])


def authorize(
    conn: psycopg.Connection,
    day: date,
    objects: list[str],
    generations: list[uuid.UUID],
    last_run: int,
    destination: str = "cubo",
) -> int | None:
    identities = [f"etag-{name}" for name in objects]
    row = conn.execute(
        "SELECT market.authorize_day_copy_deletion(%s, %s, %s, %s, %s, %s)",
        (destination, day, objects, identities, generations, last_run),
    ).fetchone()
    assert row is not None
    return row[0]


def test_only_their_services_execute_them_and_kbot_upload_reads_no_table(
    admin: psycopg.Connection, connect: Connect
) -> None:
    functions = sorted(BACKUP_EXECUTABLE)

    def allowed(role: str) -> set[str]:
        return {
            function
            for function in functions
            if admin.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, function)
            ).fetchone()[0]
        }

    assert allowed("kbot_backup") == BACKUP_EXECUTABLE
    assert allowed("kbot_upload") == UPLOAD_EXECUTABLE
    for role in ("kbot_archive", "kbot_retire", "kbot_ingest", "kbot_web"):
        assert allowed(role) == set(), role
    with connect("kbot_upload") as upload:
        for table in (*COPY_TABLES, "archive_generations", "archive_external_status"):
            with pytest.raises(errors.InsufficientPrivilege):
                upload.execute(f"SELECT 1 FROM market.{table} LIMIT 1")
        with pytest.raises(errors.InsufficientPrivilege):
            begin(upload)
    with connect("kbot_backup") as backup, pytest.raises(errors.InsufficientPrivilege):
        backup.execute("INSERT INTO market.backup_runs (name) VALUES ('a mano')")


def test_a_copy_that_begins_fails_the_ones_left_en_curso(
    connect: Connect, admin: psycopg.Connection, clean: None
) -> None:
    with connect("kbot_backup") as backup:
        first = begin(backup, "caliente-1")
        second = begin(backup, "previa-2")
        assert second > first
        assert end(backup, first, "publicada", []) == "fallida", "a later one failed it"
        assert end(backup, second, "publicada", []) == "publicada"
        assert end(backup, second, "fallida", []) == "publicada", "an end is kept"
        for name in ("", "con espacio", "../fuera"):
            with pytest.raises(errors.RaiseException, match="not a copy name"):
                begin(backup, name)
        with pytest.raises(errors.RaiseException, match="publicada or fallida"):
            end(backup, second, "en_curso", [])
        with pytest.raises(errors.RaiseException, match="unknown copy"):
            end(backup, second + 1000, "publicada", [])
    ends = admin.execute("SELECT run, state FROM market.backup_run_ends ORDER BY run")
    assert ends.fetchall() == [(first, "fallida"), (second, "publicada")]


def test_a_deletion_is_authorized_only_with_its_conditions(
    connect: Connect, partitions: Partitions, admin: psycopg.Connection, clean: None
) -> None:
    """Point 7: NULL with a copy en_curso, with a copy publicada after the last one seen,
    without an eligible generation of D whose copy is current, with a backing generation of
    another day or revoked, and with an object that already has an intention."""
    day, other = date(2019, 11, 15), date(2019, 11, 16)
    generation = eligible(connect, partitions, day)
    of_other = eligible(connect, partitions, other)
    objects = [f"dias/{day}/a.age", f"dias/{day}/b.age"]
    with connect("kbot_backup") as backup:
        seen = begin(backup)
        assert end(backup, seen, "publicada", []) == "publicada"
        running = begin(backup)
    with connect("kbot_upload") as upload:
        assert authorize(upload, day, objects, [generation], seen) is None, "a copy en_curso"
    with connect("kbot_backup") as backup:
        assert end(backup, running, "publicada", []) == "publicada"
    with connect("kbot_upload") as upload:
        assert authorize(upload, day, objects, [generation], seen) is None, "publicada after"
        assert authorize(upload, day, objects, [of_other], running) is None, "of another day"
        assert authorize(upload, date(2019, 11, 17), objects, [generation], running) is None
    with connect("kbot_archive") as archive:
        current(archive, generation, False)
    with connect("kbot_upload") as upload:
        assert authorize(upload, day, objects, [generation], running) is None, "revoked"
    with connect("kbot_archive") as archive:
        current(archive, generation, True)
    with connect("kbot_upload") as upload:
        first = authorize(upload, day, objects, [generation], running)
        assert first is not None
        assert authorize(upload, day, objects[1:], [generation], running) is None, "again"
    with connect("kbot_backup") as backup:
        on_server = authorize(backup, day, objects[1:], [generation], running, "servidor")
        assert on_server is not None and on_server != first
    rows = admin.execute(
        "SELECT destination, day, objects, identities, generations, last_run"
        " FROM market.day_copy_deletions WHERE id = %s",
        (first,),
    ).fetchall()
    assert rows == [
        ("cubo", day, objects, [f"etag-{o}" for o in objects], [str(generation)], running)
    ]


def test_bad_arguments_and_snapshots_are_refused(
    connect: Connect, partitions: Partitions, clean: None
) -> None:
    day = date(2019, 12, 15)
    generation = eligible(connect, partitions, day)
    with connect("kbot_upload") as upload:
        for destination in ("otro", None):
            with pytest.raises(errors.RaiseException, match="unknown destination"):
                authorize(upload, day, ["x"], [generation], 0, destination)  # type: ignore[arg-type]
        for objects, identities, generations in (
            ([], [], [generation]),
            (["x"], ["e", "f"], [generation]),
            (["x"], ["e"], []),
            (["x", None], ["e", "f"], [generation]),
            (["x", "y"], ["e", None], [generation]),
            (["x"], ["e"], [generation, None]),
        ):
            with pytest.raises(errors.RaiseException, match="its objects with their identities"):
                upload.execute(
                    "SELECT market.authorize_day_copy_deletion('cubo', %s, %s::text[],"
                    " %s::text[], %s::uuid[], 0)",
                    (day, objects, identities, generations),
                )
    with connect("kbot_upload", autocommit=False) as upload:
        upload.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        with pytest.raises(errors.RaiseException, match="READ COMMITTED"):
            authorize(upload, day, ["x"], [generation], 0)
        upload.rollback()


def test_an_intention_is_kept_until_its_end_and_its_names_never_come_back(
    connect: Connect, partitions: Partitions, clean: None
) -> None:
    """Point 7 and E4C4-29: the pending intentions keep the exact identities, whatever the
    currency of their generations; an end is written once; an object with an intention is
    never named again, and a copy that fixes it by class 1 ends fallida."""
    day = date(2019, 12, 20)
    generation = eligible(connect, partitions, day)
    objects = [f"dias/{day}/a.age"]
    with connect("kbot_upload") as upload:
        intention = authorize(upload, day, objects, [generation], 0)
        assert intention is not None
    with connect("kbot_archive") as archive:
        current(archive, generation, False)
    with connect("kbot_upload") as upload:
        row = upload.execute("SELECT market.pending_day_copy_deletions('cubo')").fetchone()
        assert row is not None
        (pending,) = row[0]
        assert pending["id"] == intention and pending["day"] == str(day)
        assert pending["objects"] == objects and pending["identities"] == [f"etag-{objects[0]}"]
        assert pending["generations"] == [str(generation)] and pending["last_run"] == 0
        assert upload.execute(
            "SELECT market.pending_day_copy_deletions('servidor')"
        ).fetchone() == ([],)
        has = "SELECT market.object_has_deletion_intent(%s, %s)"
        assert upload.execute(has, ("cubo", objects[0])).fetchone() == (True,)
        assert upload.execute(has, ("servidor", objects[0])).fetchone() == (False,)
        assert upload.execute(has, ("cubo", "dias/otro.age")).fetchone() == (False,)
        finish = "SELECT market.end_day_copy_deletion(%s, %s)"
        with pytest.raises(errors.RaiseException, match="borrada or no_existia"):
            upload.execute(finish, (intention, "perdida"))
        with pytest.raises(errors.RaiseException, match="unknown intention"):
            upload.execute(finish, (intention + 1000, "borrada"))
        assert upload.execute(finish, (intention, "borrada")).fetchone() == (1,)
        assert upload.execute(finish, (intention, "no_existia")).fetchone() == (0,)
        assert upload.execute("SELECT market.pending_day_copy_deletions('cubo')").fetchone() == (
            [],
        )
        assert upload.execute(has, ("cubo", objects[0])).fetchone() == (True,)
    with connect("kbot_backup") as backup:
        run = begin(backup)
        assert end(backup, run, "publicada", ["dias/otro.age", objects[0]]) == "fallida"
        later = begin(backup)
        assert end(backup, later, "publicada", ["dias/otro.age"]) == "publicada"


def test_each_service_writes_only_the_deletions_of_its_destination(
    connect: Connect, partitions: Partitions, clean: None
) -> None:
    """E4C4-33: kbot_upload authorizes and ends only those of the bucket, and kbot_backup
    only those of the server, with the permissions the services really have. So no other
    connection can create an intention of the bucket between the admission of kbot-upload
    and its upload. kbot_backup still asks whether a name of the bucket has one."""
    day = date(2019, 12, 24)
    generation = eligible(connect, partitions, day)
    bucket = [f"dia/dia-{day}/volcado.age"]
    server = [f"dia-{day}/volcado.age"]
    finish = "SELECT market.end_day_copy_deletion(%s, %s)"
    has = "SELECT market.object_has_deletion_intent(%s, %s)"
    with (
        connect("kbot_backup") as backup,
        pytest.raises(errors.InsufficientPrivilege, match=r"kbot_backup .* cubo"),
    ):
        authorize(backup, day, bucket, [generation], 0, "cubo")
    with connect("kbot_upload") as upload:
        with pytest.raises(errors.InsufficientPrivilege, match=r"kbot_upload .* servidor"):
            authorize(upload, day, server, [generation], 0, "servidor")
        of_bucket = authorize(upload, day, bucket, [generation], 0, "cubo")
        assert of_bucket is not None
    with connect("kbot_backup") as backup:
        of_server = authorize(backup, day, server, [generation], 0, "servidor")
        assert of_server is not None
        assert backup.execute(has, ("cubo", bucket[0])).fetchone() == (True,)
        with pytest.raises(errors.InsufficientPrivilege, match=r"kbot_backup .* cubo"):
            backup.execute(finish, (of_bucket, "borrada"))
    with connect("kbot_upload") as upload:
        with pytest.raises(errors.InsufficientPrivilege, match=r"kbot_upload .* servidor"):
            upload.execute(finish, (of_server, "borrada"))
        assert upload.execute(finish, (of_bucket, "borrada")).fetchone() == (1,)
    with connect("kbot_backup") as backup:
        assert backup.execute(finish, (of_server, "no_existia")).fetchone() == (1,)
    with connect("postgres") as other:
        assert other.execute(
            "SELECT d.destination, e.result FROM market.day_copy_deletions d"
            " JOIN market.day_copy_deletion_ends e ON e.deletion = d.id ORDER BY d.id"
        ).fetchall() == [("cubo", "borrada"), ("servidor", "no_existia")]


def test_the_authority_of_the_uploads_goes_through_its_role(
    connect: Connect, partitions: Partitions, clean: None, pghost: str
) -> None:
    """kbot.upload.borrados as kbot_upload: the intention is committed when ``authorize``
    returns, before any DELETE; the pending ones come back with their types; a name with an
    intention is known; the end is recorded once."""
    day = date(2019, 12, 22)
    generation = eligible(connect, partitions, day)
    authority = borrados.PgAuthority(f"host={pghost} dbname={DATABASE} user=kbot_upload")
    objects = [f"dia/dia-{day}/volcado.age", f"dia/dia-{day}/manifiesto.json"]
    assert authority.has_intent(objects[0]) is False
    with connect("kbot_backup") as backup:
        run = begin(backup)
        assert authority.authorize(day, objects, ["e1", "e2"], [str(generation)], 0) is None
        assert end(backup, run, "publicada", []) == "publicada"
    assert authority.authorize(day, objects, ["e1", "e2"], [str(generation)], run - 1) is None
    intention = authority.authorize(day, objects, ["e1", "e2"], [str(generation)], run)
    assert intention is not None
    with connect("postgres") as other:  # another session sees it: it was committed
        assert other.execute(
            "SELECT count(*) FROM market.day_copy_deletions WHERE id = %s", (intention,)
        ).fetchone() == (1,)
    assert authority.pending() == [borrados.Pending(intention, day, tuple(objects), ("e1", "e2"))]
    assert authority.has_intent(objects[1]) is True
    assert borrados.PgAuthority(authority.dsn, "servidor").has_intent(objects[1]) is False
    authority.end(intention, "borrada")
    authority.end(intention, "no_existia")  # idempotent: the first end stays
    assert authority.pending() == []
    with connect("postgres") as other:
        assert other.execute(
            "SELECT result FROM market.day_copy_deletion_ends WHERE deletion = %s", (intention,)
        ).fetchall() == [("borrada",)]


def test_kbot_backup_deletes_a_local_day_copy_with_the_protocol_and_never_makes_it_again(
    connect: Connect, partitions: Partitions, clean: None, pghost: str, tmp_path: Path
) -> None:
    """Destination servidor: what the base says of the archive, the intention with the
    SHA-256 of each file, the files gone, the end recorded; then the name is never made
    again, nor is it a pending sealed day."""
    day = date(2019, 12, 23)
    generation = eligible(connect, partitions, day)
    dsn = f"host={pghost} dbname={DATABASE} user=kbot_backup"
    name = f"{local.DAY_PREFIX}{day.isoformat()}"
    publish(tmp_path, name, b"day")
    left_out = [{"dia": day.isoformat(), "copia_de_dia": None, "generacion": str(generation)}]
    publish(tmp_path, hot_name(START), b"hot", numero_copia=0, dias_excluidos=left_out)
    eligible_now, current_now = local.server_knowledge(dsn)
    assert day in eligible_now and str(generation) in current_now
    authority = borrados.PgAuthority(dsn, "servidor")
    deleted = local.day_copies_retention(tmp_path, authority, eligible_now, current_now)
    assert [p.name for p in deleted] == [name] and not (tmp_path / name).exists()
    assert authority.pending() == []
    assert local.has_deletion_intent(dsn, name)
    assert day not in local.pending_sealed_days(tmp_path, set(), dsn)
    with pytest.raises(local.BackupError, match="never made again"):
        local.sealed_day_copy(tmp_path, tmp_path / "sin-claves.txt", day, now=START, dsn=dsn)
