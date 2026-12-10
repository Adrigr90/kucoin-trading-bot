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

import psycopg
import pytest
from psycopg import errors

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
        on_server = authorize(upload, day, objects[1:], [generation], running, "servidor")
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
