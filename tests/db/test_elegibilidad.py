"""The current external copy and the eligibility step with PostgreSQL (02 §13.1, point 4,
«E4c-4b», points 2 and 4): kbot_archive writes the copy under the lock of the external copy,
a revocation waits for a decision that holds it shared, and the step makes eligible only
the generation that an authentic result credits and whose copy is current."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Callable
from datetime import date
from pathlib import Path

import psycopg
import pytest

from kbot.archive import elegibilidad, externo

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
MAIN = "age1" + "q" * 58
RECOVERY = "age1" + "p" * 58


def generation_of(connect: Connect, day: date) -> str:
    """A generation of ``day`` with one file, verificado_fuera."""
    generation = str(uuid.uuid4())
    with connect("kbot_archive") as archive:
        archive.execute(
            "INSERT INTO market.archive_generations (generation_id, day, schema_version,"
            " format_version, snapshot_at) VALUES (%s, %s, '0005', '3', now())",
            (generation, day),
        )
        archive.execute(
            "INSERT INTO market.archive_files (generation_id, day, table_name, path,"
            " sha256, fingerprint, row_count, bytes) VALUES (%s, %s, 'candles', %s, %s, %s, 0, 1)",
            (generation, day, f"market/{day}/g{generation}/candles.parquet", "0" * 64, "0" * 64),
        )
        archive.execute(
            "INSERT INTO market.archive_generation_states (generation_id, state)"
            " VALUES (%s, 'verificado_fuera')",
            (generation,),
        )
    return generation


def others(archive: psycopg.Connection, mine: list[str]) -> dict[str, list[str]]:
    """The generations of other tests whose copy is current, kept current: the base is
    shared, and only this test's generations change."""
    return {
        g: ["f" * 32] for g, v in externo.external_status(archive).items() if v and g not in mine
    }


def status(connect: Connect, generation: str) -> list[tuple[bool, int]]:
    with connect("kbot_archive") as archive:
        rows = archive.execute(
            "SELECT vigente, discos FROM market.archive_external_status"
            " WHERE generation_id = %s ORDER BY id",
            (generation,),
        ).fetchall()
    return [(bool(v), int(d)) for v, d in rows]


def test_the_step_makes_eligible_what_an_authentic_result_credits(
    connect: Connect, partitions: Partitions, tmp_path: Path
) -> None:
    day = date(2019, 11, 3)
    partitions(day, day)
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (day,))
    credited, without_copy = generation_of(connect, day), generation_of(connect, day)
    mine = [credited, without_copy]
    with connect("kbot_archive") as archive:
        written = externo.record_external(
            archive,
            {**others(archive, mine), credited: ["a" * 32]},
            mine,
            revocations_only=False,
            evidence={credited: externo.status_horizon(archive)},  # proved now (E4C4-30)
        )
    assert sorted(written) == sorted([(credited, True), (without_copy, False)])
    assert status(connect, credited) == [(True, 1)]

    results = tmp_path / "resultados"
    results.mkdir()
    for name, generation in (("r1", credited), ("r2", without_copy)):
        document = {
            "formato": "kbot-restauracion-1",
            "id": name,
            "tipo": "integral",
            "estado": "completa",
            "identidad": MAIN,
            "dias": {
                day.isoformat(): {
                    "estado": "cargado",
                    "fuente": "parquet",
                    "generacion": generation,
                }
            },
        }
        (results / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")
        os.chmod(results / f"{name}.json", 0o640)
    info = os.stat(results / "r1.json")

    def step() -> elegibilidad.Report:
        return elegibilidad.eligibility(
            lambda: connect("kbot_archive"),
            lambda: None,
            directory=results,
            recipients=frozenset({MAIN, RECOVERY}),
            owner=info.st_uid,
            group=info.st_gid,
        )

    report = step()
    assert report.made == [credited] and report.ignored == [] and report.refused == []
    with connect("kbot_archive") as archive:
        proofs = archive.execute(
            "SELECT generation_id::text, day, result, result_sha256 FROM market.archive_proofs"
            " WHERE generation_id = ANY(%s::uuid[])",
            ([credited, without_copy],),
        ).fetchall()
    sha256 = hashlib.sha256((results / "r1.json").read_bytes()).hexdigest()
    assert proofs == [(credited, day, "r1", sha256)]
    assert step().made == []  # idempotent

    # Revoked: the step no longer asks for it, and the base refuses it anyway.
    with connect("kbot_archive") as archive:
        revoked = externo.record_external(archive, others(archive, mine), revocations_only=True)
        assert revoked == [(credited, False)]
        with pytest.raises(psycopg.errors.RaiseException, match="no current external copy"):
            archive.execute("SELECT market.make_eligible(%s, 'r1', %s)", (without_copy, "c" * 64))
    assert status(connect, credited) == [(True, 1), (False, 0)]


def test_a_revocation_waits_for_a_decision_and_gives_up_without_the_lock(
    connect: Connect, partitions: Partitions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision holds the lock of the external copy shared until it commits: the
    revocation, exclusive, cannot pass it, and fails after its lock timeout without writing
    anything."""
    monkeypatch.setattr(externo, "LOCK_TIMEOUT", "1s")
    day = date(2019, 11, 4)
    partitions(day, day)
    with connect("kbot_archive") as archive:
        archive.execute("SELECT market.seal_day(%s)", (day,))
    generation = generation_of(connect, day)
    with connect("kbot_archive") as archive:
        kept = others(archive, [generation])
        externo.record_external(
            archive,
            {**kept, generation: ["a" * 32]},
            [generation],
            revocations_only=False,
            evidence={generation: externo.status_horizon(archive)},
        )
    with connect("kbot_archive", autocommit=False) as decision:
        decision.execute("SELECT pg_advisory_xact_lock_shared(9302)")
        with (
            connect("kbot_archive") as archive,
            pytest.raises(psycopg.errors.LockNotAvailable),
        ):
            externo.record_external(archive, kept, revocations_only=True)
        decision.rollback()
    assert status(connect, generation) == [(True, 1)]
    with connect("kbot_archive") as archive:
        assert externo.record_external(archive, kept, revocations_only=True) == [
            (generation, False)
        ]
