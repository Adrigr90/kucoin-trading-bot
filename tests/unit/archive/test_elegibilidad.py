"""The eligibility step (02 §13.1, point 4, «E4c-4b», points 1 and 4) without a database: a
fake catalog stands for its queries and for ``market.make_eligible``."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.archive import elegibilidad

REPO = Path(__file__).resolve().parents[3]

MAIN = "age1" + "q" * 58
RECOVERY = "age1" + "p" * 58
OTHER_KEY = "age1" + "z" * 58
G1 = "11111111-1111-4111-8111-111111111111"
G2 = "22222222-2222-4222-8222-222222222222"
G3 = "33333333-3333-4333-8333-333333333333"
D1, D2, D3 = date(2026, 10, 19), date(2026, 10, 20), date(2026, 10, 21)
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="owners, modes and links (Linux)")


class FakeConn:
    def __init__(self) -> None:
        self.days = {G1: D1, G2: D2, G3: D3}
        self.current = {G1: True, G2: True, G3: False}
        self.eligible: dict[str, tuple[str, str]] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.refuse: set[str] = set()
        self.in_transaction = False

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        if query.startswith("SELECT g.generation_id, g.day"):
            return _Rows(
                [(g, d, f"market/{d}/g{g}/x.parquet", 1, 1, "0" * 64) for g, d in self.days.items()]
            )
        if query.startswith("SELECT DISTINCT ON (generation_id) generation_id, vigente, id"):
            return _Rows(sorted((g, c, 1) for g, c in self.current.items()))
        if query.startswith("SELECT market.make_eligible("):
            assert self.in_transaction
            generation, result, sha256 = params
            self.calls.append((generation, result, sha256))
            if generation in self.refuse:
                raise psycopg.errors.RaiseException(f"make_eligible: {generation} refused")
            if generation in self.eligible:
                return _Rows([(0,)])
            self.eligible[generation] = (result, sha256)
            return _Rows([(1,)])
        raise AssertionError(query)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        self.in_transaction = True
        try:
            yield
        finally:
            self.in_transaction = False

    def __enter__(self) -> FakeConn:
        return self

    def __exit__(self, *_: object) -> None:
        return None


class _Rows(list):  # type: ignore[type-arg]
    def fetchall(self) -> list[Any]:
        return list(self)

    def fetchone(self) -> Any:
        return self[0] if self else None


def document(identifier: str, **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "formato": "kbot-restauracion-1",
        "id": identifier,
        "tipo": "integral",
        "estado": "completa",
        "identidad": MAIN,
        "dias": {
            D1.isoformat(): {"estado": "cargado", "fuente": "parquet", "generacion": G1},
            D2.isoformat(): {"estado": "cargado", "fuente": "parquet", "generacion": G2},
            D3.isoformat(): {"estado": "cargado", "fuente": "parquet", "generacion": G3},
            "2026-10-22": {"estado": "cargado", "fuente": "copia_de_dia", "generacion": None},
        },
    }
    value.update(changes)
    return value


class Setup:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.results = tmp_path / "resultados"
        self.results.mkdir()
        self.conn = FakeConn()
        self.verified: list[str] = []
        self.monkeypatch = monkeypatch

    def put(self, name: str, value: Any, mode: int = 0o640) -> Path:
        path = self.results / name
        path.write_bytes(json.dumps(value).encode() if not isinstance(value, bytes) else value)
        os.chmod(path, mode)
        if sys.platform != "linux":  # Windows has no such modes: the one it has counts
            self.monkeypatch.setattr(elegibilidad, "RESULT_MODE", os.stat(path).st_mode & 0o777)
        return path

    def run(self, owner: int | None = None, group: int | None = None) -> elegibilidad.Report:
        info = os.stat(self.results)
        return elegibilidad.eligibility(
            lambda: self.conn,  # type: ignore[arg-type,return-value]
            lambda: self.verified.append("verified") or self.conn.current,
            directory=self.results,
            recipients=frozenset({MAIN, RECOVERY}),
            owner=info.st_uid if owner is None else owner,
            group=info.st_gid if group is None else group,
        )


@pytest.fixture
def s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    return Setup(tmp_path, monkeypatch)


def test_an_authentic_result_credits_its_parquet_days_with_a_current_copy(s: Setup) -> None:
    path = s.put("20261208T173936Z-99a186c3.json", document("20261208T173936Z-99a186c3"))
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    report = s.run()
    assert s.verified == ["verified"]  # the whole verifier first
    assert report.made == [G1, G2] and report.ignored == [] and report.refused == []
    assert s.conn.eligible == {
        G1: ("20261208T173936Z-99a186c3", sha256),
        G2: ("20261208T173936Z-99a186c3", sha256),
    }
    # G3 has no current external copy: not even asked. Idempotent: nothing new.
    assert [c[0] for c in s.conn.calls] == [G1, G2]
    assert s.run().made == [] and s.conn.eligible[G1][1] == sha256
    # Once G3 is current, the same result credits it.
    s.conn.current[G3] = True
    assert s.run().made == [G3]


def test_the_recovery_key_also_counts(s: Setup) -> None:
    s.put("r.json", document("r", identidad=RECOVERY))
    assert s.run().made == [G1, G2]


@pytest.mark.parametrize(
    ("name", "value", "why"),
    [
        ("e.json", document("e", tipo="ensayo"), "not an integral restore completa"),
        ("p.json", document("p", estado="parcial"), "not an integral restore completa"),
        ("k.json", document("k", identidad=OTHER_KEY), "not decrypted by a key"),
        ("i.json", document("other"), "names another request"),
        ("f.json", document("f", formato="otro"), "not a restore result"),
        ("j.json", b"{not json", "not JSON"),
        ("d.json", document("d", dias=[]), "no days"),
    ],
)
def test_a_result_that_is_not_authentic_is_ignored_and_the_step_goes_on(
    s: Setup, name: str, value: Any, why: str
) -> None:
    s.put(name, value)
    s.put("z.json", document("z"))
    report = s.run()
    [ignored] = report.ignored
    assert ignored.startswith(f"{name}: ") and why in ignored
    assert report.made == [G1, G2] and {c[1] for c in s.conn.calls} == {"z"}


def test_a_result_of_another_owner_or_group_credits_nothing(s: Setup) -> None:
    s.put("r.json", document("r"))
    info = os.stat(s.results / "r.json")
    for owner, group in ((info.st_uid + 1, info.st_gid), (info.st_uid, info.st_gid + 1)):
        report = s.run(owner=owner, group=group)
        assert report.made == [] and "not a file of root and kbot_archive" in report.ignored[0]
    assert s.conn.calls == []


@LINUX
def test_a_result_behind_a_link_or_with_another_mode_credits_nothing(
    s: Setup, tmp_path: Path
) -> None:
    real = tmp_path / "fuera.json"
    real.write_text(json.dumps(document("l")), encoding="utf-8")
    os.chmod(real, 0o640)
    (s.results / "l.json").symlink_to(real)
    s.put("m.json", document("m"), mode=0o644)
    report = s.run()
    assert report.made == [] and s.conn.calls == []
    assert any(i.startswith("l.json: cannot be opened") for i in report.ignored)
    assert any(i.startswith("m.json: its mode is 0644") for i in report.ignored)


def test_a_generation_of_another_day_and_a_refusal_of_the_base_are_noted(s: Setup) -> None:
    value = document("r")
    value["dias"][D2.isoformat()]["generacion"] = G1  # G1 is of D1, not of D2
    s.put("r.json", value)
    s.conn.refuse.add(G1)  # say, revoked between the reading and the call
    report = s.run()
    assert report.made == []
    assert report.refused == [
        f"r: {G1}: make_eligible: {G1} refused",
        f"r: {G1} is not of {D2}",
    ]


def test_the_keys_are_exactly_the_main_one_and_the_recovery_one(tmp_path: Path) -> None:
    path = tmp_path / "age-recipients.txt"
    path.write_text(f"# main\n{MAIN}\n\n# recovery\n{RECOVERY}\n", encoding="ascii")
    assert elegibilidad.keys(path) == {MAIN, RECOVERY}
    path.write_text(f"{MAIN}\n", encoding="ascii")
    with pytest.raises(ValueError, match="1 keys"):
        elegibilidad.keys(path)


def test_the_keys_are_read_from_the_file_as_installed() -> None:
    """E4C4-38: the installed file has a «§» in its first comment; read as ASCII, the
    eligibility failed on its first run in the server (11 Dec 2026)."""
    installed = REPO / "deploy" / "etc" / "kbot" / "age-recipients.txt"
    assert not installed.read_bytes().isascii()
    found = elegibilidad.keys(installed)
    assert len(found) == 2
    assert all(key.startswith("age1") for key in found)


def test_comments_are_free_text_but_keys_are_ascii(tmp_path: Path) -> None:
    path = tmp_path / "age-recipients.txt"
    path.write_text(f"# clave (02 §13.1)\n{MAIN}\n# recuperación\n{RECOVERY}\n", encoding="utf-8")
    assert elegibilidad.keys(path) == {MAIN, RECOVERY}
    path.write_text(f"{MAIN}\n{RECOVERY}ñ\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not ASCII"):
        elegibilidad.keys(path)
