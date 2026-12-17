"""The retirement at 90 days with PostgreSQL (02 §13.1, point 4, «E4c-4b», point 6): as
kbot_retire, from the oldest day, after checking by itself the proof, the local Parquet and
the base, and stopping at the first day that fails."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.archive import archiver, retirada
from tests.db.test_restore import _archive, _sealed_day

Connect = Callable[..., psycopg.Connection]
Partitions = Callable[[date, date], None]
MAIN = "age1" + "q" * 58
RECOVERY = "age1" + "p" * 58


class Case:
    def __init__(self, connect: Connect, partitions: Partitions, tmp_path: Path) -> None:
        self.connect = connect
        self.partitions = partitions
        self.root = tmp_path / "archivo"
        self.results = tmp_path / "resultados"
        self.root.mkdir()
        self.results.mkdir()

    def eligible(
        self, day: date, seal: Callable[[Connect, Partitions, date], None] = _sealed_day
    ) -> str:
        """``day`` sealed (by ``seal``), archived to real Parquet, credited by an authentic
        result and made eligible with its external copy current."""
        seal(self.connect, self.partitions, day)
        _archive(self.connect, self.root, [day])
        with self.connect("kbot_archive") as archive:
            row = archive.execute(
                "SELECT generation_id FROM market.archive_generations WHERE day = %s", (day,)
            ).fetchone()
            assert row is not None
            generation = str(row[0])
            identifier = f"r-{day}"
            path = self.write_result(identifier, day, generation)
            archive.execute(
                "INSERT INTO market.archive_generation_states (generation_id, state)"
                " VALUES (%s, 'verificado_fuera')",
                (generation,),
            )
            archive.execute(
                "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
                " VALUES (%s, true, 1)",
                (generation,),
            )
            made = archive.execute(
                "SELECT market.make_eligible(%s, %s, %s)",
                (generation, identifier, hashlib.sha256(path.read_bytes()).hexdigest()),
            ).fetchone()
            assert made == (1,)
        return generation

    def write_result(self, identifier: str, day: date, generation: str, **extra: Any) -> Path:
        document = {
            "formato": "kbot-restauracion-1",
            "id": identifier,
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
            **extra,
        }
        path = self.results / f"{identifier}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        os.chmod(path, 0o640)
        return path

    def retire(self) -> retirada.Report:
        info = os.stat(self.results)
        return retirada.retire(
            lambda: self.connect("kbot_retire"),
            results=self.results,
            recipients=frozenset({MAIN, RECOVERY}),
            owner=info.st_uid,
            group=info.st_gid,
            root=self.root,
        )

    def files(self, generation: str) -> dict[str, Path]:
        with self.connect("kbot_retire") as retirer:
            rows = retirer.execute(
                "SELECT table_name, path FROM market.archive_files WHERE generation_id = %s",
                (generation,),
            ).fetchall()
        return {str(table): self.root / str(path) for table, path in rows}

    def retired(self) -> dict[date, str]:
        with self.connect("kbot_retire") as retirer:
            rows = retirer.execute("SELECT day, generation_id FROM market.archive_retirements")
            return {row[0]: str(row[1]) for row in rows}

    def partitions_of(self, day: date) -> int:
        with self.connect("postgres") as admin:
            row = admin.execute(
                "SELECT count(*) FROM pg_catalog.pg_class WHERE relname LIKE %s",
                (f"%\\_p{day:%Y%m%d}",),
            ).fetchone()
        return int(row[0]) if row else 0


@pytest.fixture
def case(connect: Connect, partitions: Partitions, tmp_path: Path) -> Case:
    return Case(connect, partitions, tmp_path)


def test_it_retires_from_the_oldest_and_stops_at_the_first_that_fails(case: Case) -> None:
    first, second = date(2019, 8, 3), date(2019, 8, 4)
    g1, g2 = case.eligible(first), case.eligible(second)
    candle = case.files(g1)["candles"]
    original = candle.read_bytes()
    candle.write_bytes(original + b"x")  # its producer changed the Parquet
    report = case.retire()
    assert report.retired == []
    assert report.stopped is not None and "candles is not the archived file" in report.stopped
    assert first not in case.retired() and second not in case.retired()  # none after it
    candle.write_bytes(original)
    report = case.retire()
    assert report.retired == [(first, g1), (second, g2)] and report.stopped is None
    assert case.retired()[first] == g1 and case.retired()[second] == g2
    assert case.partitions_of(first) == 0 and case.partitions_of(second) == 0
    assert case.retire().retired == []


@pytest.mark.parametrize("change", ["bytes", "mode", "day", "gone"])
def test_a_proof_that_does_not_hold_now_retires_nothing(case: Case, change: str) -> None:
    day = {"bytes": date(2019, 8, 10), "mode": date(2019, 8, 11)}.get(
        change, date(2019, 8, 12) if change == "day" else date(2019, 8, 13)
    )
    generation = case.eligible(day)
    path = case.results / f"r-{day}.json"
    if change == "bytes":
        case.write_result(f"r-{day}", day, generation, nota="otra")
    elif change == "mode":
        os.chmod(path, 0o644)
    elif change == "day":
        case.write_result(f"r-{day}", day, "00000000-0000-4000-8000-000000000000")
    else:
        path.unlink()
    report = case.retire()
    assert report.retired == [] and report.stopped is not None, report
    assert day not in case.retired() and case.partitions_of(day) == len(archiver.TABLES)


def test_a_base_that_is_not_what_was_archived_retires_nothing(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = date(2019, 8, 17)
    case.eligible(day)
    real = archiver.day_fingerprint

    def other(conn: psycopg.Connection, table: archiver.Table, when: date) -> Any:
        found = real(conn, table, when)
        if table.name == "candles":
            found.add(tuple(None for _ in table.columns))  # one row more than archived
        return found

    monkeypatch.setattr(archiver, "day_fingerprint", other)
    report = case.retire()
    assert report.retired == [] and report.stopped is not None
    assert "candles is not what" in report.stopped
    assert day not in case.retired()


def test_without_a_current_copy_or_with_a_copy_running_nothing_is_retired(
    case: Case, connect: Connect
) -> None:
    day = date(2019, 8, 24)
    generation = case.eligible(day)
    with connect("kbot_archive") as archive:
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, false, 0)",
            (generation,),
        )
    assert case.retire() == retirada.Report()  # not even a candidate
    with connect("kbot_archive") as archive:
        archive.execute(
            "INSERT INTO market.archive_external_status (generation_id, vigente, discos)"
            " VALUES (%s, true, 1)",
            (generation,),
        )
    with connect("postgres", autocommit=False) as running:
        running.execute("SELECT pg_advisory_xact_lock(9301)")  # as a copy holds its locks
        report = case.retire()
        running.rollback()
    assert report.retired == [] and report.stopped is not None
    assert "not obtained in 5 s" in report.stopped
    assert case.retire().retired == [(day, generation)]
