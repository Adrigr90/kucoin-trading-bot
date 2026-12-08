"""How the mutation tool of F4-E3 classifies a measure (F4E3-22): only a failure by rules G
catches a mutant."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tools import mutantes_riesgo as tool

HEADER = "=================================== FAILURES ===================================\n"
SUMMARY = "=========================== short test summary info ============================\n"


def failure(name: str, message: str) -> str:
    return (
        f"________________________________ {name} ________________________________\n"
        "\n    def test():\n>       machine.step()\n"
        f"E       {message}\n\ntests/unit/risk/test_gate_fault_model.py:900: Error\n"
    )


def output(*failures: tuple[str, str]) -> str:
    sections = "".join(failure(name, message) for name, message in failures)
    summary = "".join(f"FAILED {name} - {message}\n" for name, message in failures)
    return f"F.\n{HEADER}{sections}{SUMMARY}{summary}{len(failures)} failed, 1 passed in 1.0s\n"


RULE_G5 = "AssertionError: G5 | G5: ampliacion aprobada"
RULE_G16 = "AssertionError: G16 | G16: bloqueos de cuenta de más [] y de menos ['sin_watchdog']"
DEFECT = "TypeError: unexpected defect"


@pytest.mark.parametrize(
    ("returncode", "stdout", "how", "outcome", "rules"),
    [
        (0, "19 passed in 1.0s\n", "fijas", "ESCAPA", ()),
        (1, output(("test_trace_g5", RULE_G5)), "fijas", "CAZADO", ("G5",)),
        (1, output(("test_trace_g16", RULE_G16)), "fijas", "OTRA_REGLA", ("G16",)),
        (1, output(("TestGateStates.runTest", RULE_G16)), "azar", "OTRA_REGLA", ("G16",)),
        (1, output(("test_trace_g5", DEFECT)), "fijas", "ERROR", ()),
        # a failure by a rule does not hide another failure without any
        (1, output(("test_a", DEFECT), ("test_b", RULE_G5)), "fijas", "ERROR", ()),
        (1, output(("test_b", RULE_G5), ("test_a", DEFECT)), "fijas", "ERROR", ()),
        (1, "1 failed in 1.0s\n", "fijas", "ERROR", ()),
        (2, "ERROR collecting tests/unit/risk/test_gate_fault_model.py\n", "fijas", "ERROR", ()),
        (4, "", "azar", "ERROR", ()),
    ],
)
def test_each_outcome(returncode, stdout, how, outcome, rules) -> None:
    measure = tool.classify(returncode, stdout, "G5", how)
    assert (measure.outcome, measure.rules) == (outcome, rules)


def test_the_example_of_the_search_is_read_from_the_generate_phase() -> None:
    stdout = output(("TestGateStates.runTest", RULE_G5)) + "  - 41 passing, 1 failing\n"
    measure = tool.classify(1, stdout, "G5", "azar")
    assert (measure.outcome, measure.example) == ("CAZADO", 42)


@pytest.mark.parametrize(
    ("stdout", "code"),
    [
        (output(("test_trace_g5", DEFECT)), 2),  # a defect is not a catch
        (output(("test_trace_g16", RULE_G16)), 1),  # a trace without the mutant's own rule
        (output(("test_trace_g5", RULE_G5)), 0),
    ],
)
def test_main_never_ends_well_on_a_defect_and_restores_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, code: int
) -> None:
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")  # the tool reads and writes bytes
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    seen: list[str] = []

    def run(selection: list[str], examples: int, stats: bool) -> tuple[int, str]:
        seen.append(target.read_bytes().decode("utf-8"))
        return 1, stdout

    monkeypatch.setattr(tool, "_run", run)
    assert tool.main(["--how", "fijas"]) == code
    assert seen == ["value = 2\n"]
    assert target.read_bytes() == b"value = 1\n"


def _real_pytest(tmp_path: Path, raised: str) -> tuple[int, str]:
    """What a real pytest prints for a test that raises ``raised`` (F4E3-22)."""
    test = tmp_path / "test_causa.py"
    test.write_text(f"def test_causa():\n    raise {raised}\n", encoding="utf-8")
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
            str(test),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )
    return done.returncode, done.stdout


G5 = 'AssertionError("G5 | G5: ampliacion aprobada")'
G16 = 'AssertionError("G16 | G16: bloqueos de cuenta")'


@pytest.mark.parametrize(
    ("raised", "outcome", "rules"),
    [
        (G5, "CAZADO", ("G5",)),
        ('TypeError("unexpected defect")', "ERROR", ()),
        (f'ExceptionGroup("dos", [{G5}, {G16}])', "CAZADO", ("G5", "G16")),
        (f'ExceptionGroup("mixto", [{G5}, TypeError("unexpected defect")])', "ERROR", ()),
        (
            f'ExceptionGroup("anidado", [{G5}, ExceptionGroup("dentro", [KeyError("k")])])',
            "ERROR",
            (),
        ),
        ('AssertionError("sin regla")', "ERROR", ()),
    ],
    ids=["regla", "defecto", "grupo_de_reglas", "grupo_mixto", "grupo_anidado", "aserto_sin_regla"],
)
def test_every_cause_of_a_real_failure_must_be_a_rule(
    tmp_path: Path, raised: str, outcome: str, rules: tuple[str, ...]
) -> None:
    returncode, stdout = _real_pytest(tmp_path, raised)
    assert returncode == 1
    measure = tool.classify(returncode, stdout, "G5", "azar")
    assert (measure.outcome, measure.rules) == (outcome, rules)


def test_main_ends_with_2_on_a_real_mixed_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _real_pytest(tmp_path, f'ExceptionGroup("mixto", [{G5}, TypeError("unexpected defect")])')
    target = tmp_path / "modulo.py"
    target.write_bytes(b"value = 1\n")
    mutant = tool.Mutant("prueba", "G5", (tool.Edit(target, "value = 1\n", "value = 2\n"),))
    monkeypatch.setattr(tool, "MUTANTS", (mutant,))
    monkeypatch.setattr(tool, "_run", lambda selection, examples, stats: run)
    assert tool.main(["--how", "azar"]) == 2
    assert target.read_bytes() == b"value = 1\n"
