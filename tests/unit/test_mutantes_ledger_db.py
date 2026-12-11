"""The mutants of the ledger in PostgreSQL (F5-E1b): each one changes what the ``0006``
installs or the adapter; a run is classified by the causes the plugin wrote and by its close,
never by the name of the test that failed (F5E1B-04); and nothing is measured outside the
database of the tests (F5E1B-05). The database here is a fake that keeps what it was given."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from tools import mutantes_ledger_db as tool

SQL = tool.MIGRATION.read_text(encoding="utf-8")
MEASURE = tool.measure
DESTINO = "servidor-de-pruebas"  # never connected: the base is a fake


@pytest.mark.parametrize("mutant", tool.MUTANTS, ids=lambda m: m.number)
def test_each_mutant_changes_the_migration_or_the_adapter(mutant: tool.Mutant) -> None:
    assert sum(map(bool, (mutant.function, mutant.drop, mutant.file))) == 1
    if mutant.function is not None:
        assert SQL.count(mutant.old) == 1
        assert mutant.new not in mutant.old
    if mutant.file is not None:
        assert mutant.file == tool.ADAPTER
        assert mutant.file.read_text(encoding="utf-8").count(mutant.old) == 1
        assert mutant.new not in mutant.old
    for name in mutant.drop:
        table = name.removesuffix("_grupo")
        trigger = f"CREATE CONSTRAINT TRIGGER {name}\n    AFTER INSERT ON ledger.{table}\n"
        assert SQL.count(trigger) == 1


# A fake database --------------------------------------------------------------------------


class Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.rows[0] if self.rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows


class FakeBase:
    """The two functions (each the whole migration under a first line with its name, so that
    every mutant finds its text once) and the four triggers of the group."""

    def __init__(self) -> None:
        self.functions = {s: f"-- {s}\n{SQL}" for s in (tool.POST_EVENT, tool.CHECK_GROUP)}
        self.triggers = {n: f"CREATE CONSTRAINT TRIGGER {n} ..." for n in tool.GROUP_TRIGGERS}
        self.original = (dict(self.functions), dict(self.triggers))
        self.touched = 0

    def __enter__(self) -> FakeBase:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> Rows:
        if sql.startswith("SELECT pg_get_functiondef"):
            return Rows([(self.functions[params[0]],)])
        if sql.startswith("SELECT t.tgname"):
            return Rows(list(self.triggers.items()))
        if sql.startswith("-- "):
            self.functions[sql.split("\n", 1)[0][3:]] = sql
        elif sql.startswith("DROP TRIGGER "):
            del self.triggers[sql.split()[2]]
        elif sql.startswith("CREATE CONSTRAINT TRIGGER "):
            self.triggers[sql.split()[3]] = sql
        else:
            raise AssertionError(f"unexpected SQL: {sql[:60]}")
        self.touched += 1
        return Rows([])

    def as_installed(self) -> bool:
        return (self.functions, self.triggers) == self.original


def close(
    status: int, failures: int = 0, interrupted: bool = False, omitted: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "fin": True,
        "estado": status,
        "fallos": failures,
        "recogidas": 30,
        "terminadas": 30,
        "interrumpida": interrupted,
        "omitidas": list(omitted),
    }


def failure(*causes: tuple[str, str]) -> dict[str, Any]:
    return {
        "test": "tests/db/test_ledger.py::test_the_same_request_gives_its_group",
        "fase": "call",
        "causas": [{"tipo": t, "mensaje": m} for t, m in causes],
    }


WHOLE: tool.Run = (0, "", [close(0)])
RULE = ("builtins.AssertionError", "B1 | another request with the same key was booked")
CASES: dict[str, tool.Run] = {
    "una aserción de su regla": (1, "", [failure(RULE), close(1, 1)]),
    "una aserción de otra regla": (
        1,
        "",
        [failure(("builtins.AssertionError", "B2 | the statements committed")), close(1, 1)],
    ),
    "ninguna prueba falla": WHOLE,
    "un TypeError": (1, "", [failure(("builtins.TypeError", "unhashable")), close(1, 1)]),
    "un error de permisos": (
        1,
        "",
        [failure(("psycopg.errors.InsufficientPrivilege", "permission denied")), close(1, 1)],
    ),
    "una aserción sin regla": (
        1,
        "",
        [failure(("builtins.AssertionError", "assert 1 == 2")), close(1, 1)],
    ),
    "un XPASS(strict) sin causa": (1, "", [failure(), close(1, 1)]),
    "una sesión interrumpida": (1, "", [failure(RULE), close(1, 1, interrupted=True)]),
    "una sesión sin cierre": (1, "", [failure(RULE)]),
    "una prueba omitida": (0, "", [close(0, omitted=("tests/db/test_ledger.py::x call",))]),
    "un fallo con causas mezcladas": (
        1,
        "",
        [failure(RULE, ("builtins.TypeError", "x")), close(1, 1)],
    ),
}
EXPECTED = {
    "una aserción de su regla": ("CAZADO", 0),
    "una aserción de otra regla": ("OTRA_REGLA", 1),
    "ninguna prueba falla": ("VIVO", 1),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_run_is_classified_by_its_causes_and_its_close(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """F5E1B-04: only an assertion of the rule of the mutant, in a whole run, catches it;
    every other end is an ERROR and the exit is 2. The base is always put back."""
    fake = FakeBase()
    runs = iter([WHOLE, CASES[case]])
    mutant = tool.MUTANTS[0]  # 18, rule B1, a function of the base
    assert mutant.rule == "B1"
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    monkeypatch.setattr(
        tool, "measure", lambda d: MEASURE(d, (mutant,), lambda _d: next(runs), lambda _d: fake)
    )
    status = tool.main(["--destino", DESTINO])
    verdict, code = EXPECTED.get(case, ("ERROR", 2))
    out = capsys.readouterr().out
    assert status == code, out
    assert out.splitlines()[-1].endswith(f"{verdict} 18"), out
    assert fake.touched > 0
    assert fake.as_installed()


@pytest.mark.parametrize("stop", [KeyboardInterrupt, RuntimeError])
@pytest.mark.parametrize("index", range(len(tool.MUTANTS) - 1))
def test_a_stopped_run_puts_the_base_back(index: int, stop: type[BaseException]) -> None:
    fake = FakeBase()
    mutant = tool.MUTANTS[index]

    def run(_destino: str) -> tool.Run:
        if fake.as_installed():
            return WHOLE
        raise stop("parada")

    with pytest.raises(stop):
        MEASURE(DESTINO, (mutant,), run, lambda _d: fake)
    assert fake.touched > 0
    assert fake.as_installed()


def test_a_file_mutant_puts_the_file_back(tmp_path: Path) -> None:
    fake = FakeBase()
    adapter = tmp_path / "db.py"
    text = tool.ADAPTER.read_text(encoding="utf-8")
    adapter.write_text(text, encoding="utf-8")
    real = tool.MUTANTS[-1]
    mutant = tool.Mutant(
        real.number, real.name, real.rule, old=real.old, new=real.new, file=adapter
    )
    seen: list[bool] = []

    def run(_destino: str) -> tool.Run:
        seen.append(adapter.read_text(encoding="utf-8") == text)
        if len(seen) == 1:
            return WHOLE
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        MEASURE(DESTINO, (mutant,), run, lambda _d: fake)
    assert seen == [True, False]
    assert adapter.read_text(encoding="utf-8") == text
    assert fake.as_installed()


@pytest.mark.parametrize(
    "baseline",
    [
        (0, "", [close(0, omitted=("tests/db/test_ledger.py::x setup",))]),
        (1, "", [failure(RULE), close(1, 1)]),
        (0, "", []),
    ],
    ids=["omitida", "falla", "sin cierre"],
)
def test_a_baseline_that_is_not_whole_touches_no_base(baseline: tool.Run) -> None:
    def never(_destino: str) -> None:
        raise AssertionError("ha abierto la base")

    lines = MEASURE(DESTINO, tool.MUTANTS, lambda _d: baseline, never)
    assert [verdict for verdict, _ in lines] == ["ERROR"]


@pytest.mark.parametrize(
    ("env", "argv"),
    [
        ({}, ["--destino", DESTINO]),
        ({"KBOT_TEST_DB": "0"}, ["--destino", DESTINO]),
        ({"KBOT_TEST_DB": "1"}, []),
        ({"KBOT_TEST_DB": "1"}, ["--destino", "  "]),
    ],
    ids=["sin bandera", "bandera 0", "sin destino", "destino en blanco"],
)
def test_without_the_test_context_nothing_is_measured(
    env: dict[str, str], argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F5E1B-05: without KBOT_TEST_DB=1 and an explicit --destino it ends with 2 before it
    connects or runs anything."""
    monkeypatch.delenv("KBOT_TEST_DB", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    def never(*_args: object) -> None:
        raise AssertionError("ha medido")

    monkeypatch.setattr(tool, "measure", never)
    monkeypatch.setattr(tool, "_connect", never)
    monkeypatch.setattr(tool, "_run", never)
    assert tool.main(argv) == 2


def test_a_database_error_ends_with_2(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_destino: str) -> None:
        raise psycopg.OperationalError("no hay servidor")

    monkeypatch.setenv("KBOT_TEST_DB", "1")
    monkeypatch.setattr(tool, "measure", broken)
    assert tool.main(["--destino", DESTINO]) == 2


def test_the_last_line_holds_the_whole_measure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lines = [
        ("BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones"),
        ("CAZADO", "18 (la huella, B1): B1, falla"),
        ("VIVO", "21 (el recuento, B2): las pruebas pasan"),
        ("CAZADO", "23 (la cola, B2): B2, falla"),
    ]
    monkeypatch.setenv("KBOT_TEST_DB", "1")
    monkeypatch.setattr(tool, "measure", lambda _destino: lines)
    assert tool.main(["--destino", DESTINO]) == 1
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == (
        "RESUMEN sin mutante: las pruebas pasan, enteras y sin omisiones; CAZADO 18, 23; VIVO 21"
    )
