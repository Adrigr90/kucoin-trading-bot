"""How the mutation tool of F4-E3 classifies a measure (F4E3-22): only a failure whose every
cause is a rule G catches a mutant. The causes come from the exception objects, written by the
plugin tools/mutantes_causas.py, not from what pytest prints, and only a run that closed with
every failing report written measures anything."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools import mutantes_riesgo as tool

REPO = Path(__file__).resolve().parents[2]

RULE_G5 = ("builtins.AssertionError", "G5 | G5: ampliacion aprobada")
RULE_G16 = ("builtins.AssertionError", "G16 | G16: bloqueos de cuenta de más []")
DEFECT = ("builtins.TypeError", "unexpected defect")


def failure(test: str, *causes: tuple[str, str], phase: str = "call") -> tool.Failure:
    return {
        "test": test,
        "fase": phase,
        "causas": [{"tipo": kind, "mensaje": message} for kind, message in causes],
    }


def closed(returncode: int, failures: list[tool.Failure]) -> list[tool.Failure]:
    """The lines of a run that ended with ``returncode``, its close after ``failures``."""
    return [*failures, {"fin": True, "estado": returncode, "fallos": len(failures)}]


@pytest.mark.parametrize(
    ("returncode", "failures", "how", "outcome", "rules"),
    [
        (0, [], "fijas", "ESCAPA", ()),
        (1, [failure("test_trace_g5", RULE_G5)], "fijas", "CAZADO", ("G5",)),
        (1, [failure("test_trace_g16", RULE_G16)], "fijas", "OTRA_REGLA", ("G16",)),
        (1, [failure("TestGateStates::runTest", RULE_G16)], "azar", "OTRA_REGLA", ("G16",)),
        (1, [failure("test_trace_g5", RULE_G5, RULE_G16)], "fijas", "CAZADO", ("G5", "G16")),
        (1, [failure("test_trace_g5", DEFECT)], "fijas", "ERROR", ()),
        # a failure by a rule does not hide another failure, or another cause, without any
        (1, [failure("test_a", DEFECT), failure("test_b", RULE_G5)], "fijas", "ERROR", ()),
        (1, [failure("test_b", RULE_G5), failure("test_a", DEFECT)], "fijas", "ERROR", ()),
        (1, [failure("test_b", RULE_G5, DEFECT)], "fijas", "ERROR", ()),
        # a rule's text in another kind of exception is not a rule
        (1, [failure("test_b", ("builtins.ValueError", RULE_G5[1]))], "fijas", "ERROR", ()),
        (1, [failure("test_b", RULE_G5, phase="teardown")], "fijas", "CAZADO", ("G5",)),
        (1, [failure("test_b")], "fijas", "ERROR", ()),
        (1, [], "fijas", "ERROR", ()),
        (2, [], "fijas", "ERROR", ()),
        (4, [], "azar", "ERROR", ()),
    ],
)
def test_each_outcome(returncode, failures, how, outcome, rules) -> None:
    measure = tool.classify(returncode, "", closed(returncode, failures), "G5", how)
    assert (measure.outcome, measure.rules) == (outcome, rules)


CAUGHT = [failure("test_trace_g5", RULE_G5)]
END = {"fin": True, "estado": 1, "fallos": 1}


@pytest.mark.parametrize(
    ("returncode", "lines"),
    [
        (1, CAUGHT),  # cut short: no close
        (0, []),  # not even an escape counts without a close
        (1, [*CAUGHT, END, END]),  # two closes
        (1, [END, *CAUGHT]),  # a close that is not the last line
        (1, [*CAUGHT, {**END, "estado": 0}]),  # the close and pytest disagree on the end
        (1, [*CAUGHT, {**END, "fallos": 2}]),  # a failing report that was not written
        (1, [*CAUGHT, *CAUGHT, END]),  # a line written twice
    ],
)
def test_a_run_without_its_close_or_with_another_count_measures_nothing(
    returncode: int, lines: list[tool.Failure]
) -> None:
    assert tool.classify(returncode, "", lines, "G5", "fijas").outcome == "ERROR"


def test_the_example_of_the_search_is_read_from_the_generate_phase() -> None:
    failures = closed(1, [failure("TestGateStates::runTest", RULE_G5)])
    measure = tool.classify(1, "  - 41 passing, 1 failing\n", failures, "G5", "azar")
    assert (measure.outcome, measure.example) == ("CAZADO", 42)


@pytest.mark.parametrize(
    ("failures", "code"),
    [
        ([failure("test_trace_g5", DEFECT)], 2),  # a defect is not a catch
        ([failure("test_trace_g16", RULE_G16)], 1),  # a trace without the mutant's own rule
        ([failure("test_trace_g5", RULE_G5)], 0),
    ],
)
def test_main_never_ends_well_on_a_defect_and_restores_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failures: list[tool.Failure], code: int
) -> None:
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")  # the tool reads and writes bytes
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    seen: list[str] = []

    def run(selection: list[str], examples: int, stats: bool) -> tuple[int, str, list]:
        seen.append(target.read_bytes().decode("utf-8"))
        return 1, "", closed(1, failures)

    monkeypatch.setattr(tool, "_run", run)
    assert tool.main(["--how", "fijas"]) == code
    assert seen == ["value = 2\n"]
    assert target.read_bytes() == b"value = 1\n"


TEST_FILE = """import decimal


class Raro(Exception):
    pass


class Grupo(ExceptionGroup):
    pass


def test_causa():
    raise {raised}
"""


def _real_pytest(tmp_path: Path, raised: str) -> tuple[int, str, list[tool.Failure]]:
    """What a real pytest, with the tool's plugin, writes for a test that raises ``raised``."""
    return _real_pytest_on(tmp_path, TEST_FILE.format(raised=raised))


def _real_pytest_on(tmp_path: Path, source: str) -> tuple[int, str, list[tool.Failure]]:
    """What a real pytest, with the tool's plugin, writes for the test file ``source``."""
    (tmp_path / "test_causa.py").write_text(source, encoding="utf-8")
    written = tmp_path / "causas.jsonl"
    path = os.pathsep.join(p for p in (str(REPO), os.environ.get("PYTHONPATH")) if p)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "-p",
            tool.PLUGIN,
            "test_causa.py",
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env=dict(os.environ, KBOT_CAUSAS=str(written), PYTHONPATH=path),
    )
    return done.returncode, done.stdout, tool.read_failures(written)


G5 = 'AssertionError("G5 | G5: ampliacion aprobada")'
G16 = 'AssertionError("G16 | G16: bloqueos de cuenta")'
INEXACT = 'decimal.Inexact("inexacto")'
BY_ZERO = 'decimal.DivisionByZero("entre cero")'
OWN = 'Raro("sin sufijo")'

# every case of F4E3-22, also those of the third review: decimal.Inexact and
# decimal.DivisionByZero, in mixed and nested groups, and an exception of the test's own
CASES = {
    "regla": (G5, "CAZADO", ("G5",)),
    "aserto_sin_regla": ('AssertionError("sin regla")', "ERROR", ()),
    "defecto": ('TypeError("unexpected defect")', "ERROR", ()),
    "grupo_de_reglas": (f'ExceptionGroup("dos", [{G5}, {G16}])', "CAZADO", ("G5", "G16")),
    "grupo_anidado_de_reglas": (
        f'ExceptionGroup("fuera", [{G5}, ExceptionGroup("dentro", [{G16}])])',
        "CAZADO",
        ("G5", "G16"),
    ),
    "grupo_mixto": (f'ExceptionGroup("mixto", [{G5}, TypeError("defecto")])', "ERROR", ()),
    "grupo_anidado": (
        f'ExceptionGroup("anidado", [{G5}, ExceptionGroup("dentro", [KeyError("k")])])',
        "ERROR",
        (),
    ),
    "inexacto": (INEXACT, "ERROR", ()),
    "grupo_mixto_inexacto": (f'ExceptionGroup("mixto", [{G5}, {INEXACT}])', "ERROR", ()),
    "grupo_anidado_entre_cero": (
        f'ExceptionGroup("fuera", [{G5}, ExceptionGroup("dentro", [{BY_ZERO}])])',
        "ERROR",
        (),
    ),
    "propia": (OWN, "ERROR", ()),
    "grupo_mixto_propia": (f'ExceptionGroup("mixto", [{G5}, {OWN}])', "ERROR", ()),
    # a group of another kind, like Hypothesis' FlakyFailure, is a cause, not a container
    "grupo_de_otra_clase": (f'Grupo("otro", [{G5}])', "ERROR", ()),
}


@pytest.mark.parametrize(("raised", "outcome", "rules"), CASES.values(), ids=CASES.keys())
def test_every_cause_of_a_real_failure_must_be_a_rule(
    tmp_path: Path, raised: str, outcome: str, rules: tuple[str, ...]
) -> None:
    returncode, stdout, failures = _real_pytest(tmp_path, raised)
    assert returncode == 1, stdout
    measure = tool.classify(returncode, stdout, failures, "G5", "azar")
    assert (measure.outcome, measure.rules) == (outcome, rules)


@pytest.mark.parametrize(
    "case", ["grupo_mixto", "grupo_mixto_inexacto", "grupo_anidado_entre_cero", "propia"]
)
def test_main_ends_with_2_on_a_real_failure_without_a_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    run = _real_pytest(tmp_path, CASES[case][0])
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    monkeypatch.setattr(tool, "_run", lambda selection, examples, stats: run)
    assert tool.main(["--how", "azar"]) == 2
    assert target.read_bytes() == b"value = 1\n"


def test_main_ends_with_0_on_a_real_group_of_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _real_pytest(tmp_path, CASES["grupo_anidado_de_reglas"][0])
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    monkeypatch.setattr(tool, "_run", lambda selection, examples, stats: run)
    assert tool.main(["--how", "azar"]) == 0


RULE = 'raise AssertionError("G5 | G5: ampliacion aprobada")'
XPASS = """@pytest.mark.xfail(strict=True)
def test_{name}():
    pass
"""
BY_RULE = """def test_{name}():
    {RULE}
"""

# the fourth review of F4E3-22: a failure by a rule next to a failing report without an
# exception, in both orders, and a run cut short after a failure by a rule
INCOMPLETE = {
    "regla_y_xpass": "import pytest\n\n\n"
    + BY_RULE.format(name="a", RULE=RULE)
    + "\n\n"
    + XPASS.format(name="b"),
    "xpass_y_regla": "import pytest\n\n\n"
    + XPASS.format(name="a")
    + "\n\n"
    + BY_RULE.format(name="b", RULE=RULE),
    "regla_y_corte": "import os\n\n\n"
    + BY_RULE.format(name="a", RULE=RULE)
    + "\n\ndef test_b():\n    os._exit(1)\n",
}


@pytest.mark.parametrize("source", INCOMPLETE.values(), ids=INCOMPLETE.keys())
def test_a_real_run_with_a_failure_beside_the_rule_or_cut_short_measures_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    run = _real_pytest_on(tmp_path, source)
    returncode, stdout, lines = run
    assert returncode == 1, stdout
    assert any(line.get("causas") for line in lines)  # the rule G5 was written
    assert tool.classify(*run, "G5", "fijas").outcome == "ERROR"
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    monkeypatch.setattr(tool, "_run", lambda selection, examples, stats: run)
    assert tool.main(["--how", "fijas"]) == 2
    assert target.read_bytes() == b"value = 1\n"


def test_a_real_xpass_is_written_without_causes(tmp_path: Path) -> None:
    returncode, stdout, lines = _real_pytest_on(
        tmp_path, "import pytest\n\n\n" + XPASS.format(name="a")
    )
    assert returncode == 1, stdout
    assert lines == [
        {"test": "test_causa.py::test_a", "fase": "call", "causas": []},
        {"fin": True, "estado": 1, "fallos": 1},
    ]
