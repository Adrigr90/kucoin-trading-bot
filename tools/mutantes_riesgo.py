"""Mutation testing of the state test of F4-E3 (02 §6.10.8): it puts back, one at a time, the 19
bugs the design lists, and checks that the test catches each one with its rule.

Each mutant is measured twice, apart, each on a clean Hypothesis database: by the fixed traces
(``test_trace_*``, how many of them fail) and by the random search alone (``TestGateStates``),
which ``--repeat`` runs several times, each with its own random draws. The search catches a
mutant only if every repetition does, and the line gives the example of the generate phase in
which it first failed.

A step of the state test fails with every rule it finds broken (``G7, G16 | ...``). The line
shows those rules and says whether the one the design assigns to the mutant is among them. A
measure catches a mutant only when a test fails (pytest ends with 1); any other end (an error
collecting the tests, an internal error, an interruption) measures nothing: it is shown as ERROR,
and the tool then ends with 2.

Usage, from the repository root (it restores every file it touches, also when stopped with
Ctrl+C; never while another test is running on the same checkout)::

    python -m tools.mutantes_riesgo [--examples N] [--repeat N] [--only TEXT ...]
                                    [--how fijas,azar]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STATES = REPO / "src" / "kbot" / "risk" / "states.py"
GATE = REPO / "src" / "kbot" / "risk" / "gate.py"
REFERENCES = REPO / "src" / "kbot" / "risk" / "references.py"
TEST = "tests/unit/risk/test_gate_fault_model.py"


@dataclass(frozen=True)
class Edit:
    path: Path
    old: str
    new: str


@dataclass(frozen=True)
class Mutant:
    label: str
    rule: str
    edits: tuple[Edit, ...]


MUTANTS = (
    Mutant(
        "aprobar entradas con limite_diario",
        "G1",
        (
            Edit(
                GATE,
                "    if block is not None:\n",
                '    if block not in (None, "limite_diario"):\n',
            ),
            Edit(
                GATE,
                '    if evaluation.state.strategy_mode != "normal":\n',
                '    if evaluation.state.strategy_mode not in ("normal", "sombra"):\n',
            ),
        ),
    ),
    Mutant(
        "saltarse el presupuesto Cap_B2",
        "G2",
        (
            Edit(
                GATE,
                "    budget = min(valuation.r_max, cap_b2)\n",
                "    budget = valuation.r_max\n",
            ),
        ),
    ),
    Mutant(
        "no mirar D20",
        "G3",
        (
            Edit(
                GATE,
                "    if any(value < 0 for _, value in checked):\n",
                "    if any(value < 0 for _, value in ()):\n",
            ),
        ),
    ),
    Mutant(
        "rechazar un cierre válido en HALT_DD",
        "G4",
        (
            Edit(
                GATE,
                '    if intent.kind == "cierre":\n        metadata = instrument.metadata\n',
                '    if intent.kind == "cierre" and "halt_dd" in evaluation.account_blocks:\n'
                '        return _reject(intent, "halt_dd", evaluation)\n'
                '    if intent.kind == "cierre":\n        metadata = instrument.metadata\n',
            ),
        ),
    ),
    Mutant(
        "permitir una ampliación",
        "G5",
        (
            Edit(
                GATE,
                '        return _reject(intent, "ampliacion_no_admitida", evaluation)\n',
                '        return Decision("aprobada", "ampliacion", intent)\n',
            ),
        ),
    ),
    Mutant(
        "no cancelar las reservas al empezar limite_diario",
        "G6",
        (Edit(STATES, '        ("limite_diario", at),\n', ""),),
    ),
    Mutant(
        "levantar halt_dd en el corte",
        "G7",
        (
            Edit(
                STATES,
                '        state["daily_limit_until"] = None\n',
                '        state["daily_limit_until"] = None\n'
                '        state["halt_dd_since"] = None\n',
            ),
        ),
    ),
    Mutant(
        "partir del estado inicial al perder el estado",
        "G7",
        (
            Edit(
                STATES,
                "        previous = lost_state(at)\n",
                "        previous = initial_state(at, limits)\n",
            ),
        ),
    ),
    Mutant(
        "E0 desde una equity anterior al corte",
        "G8",
        (
            Edit(
                STATES,
                '        state["e0_exact"] = None\n        state["e0_at"] = None\n'
                '        state["e0_degraded"] = False\n',
                "",
            ),
        ),
    ),
    Mutant(
        "pico con precios antiguos",
        "G9",
        (Edit(REFERENCES, "        and valuation.all_fresh\n", ""),),
    ),
    Mutant(
        "deshacer reiniciar_pico con el capital inicial",
        "G9",
        (
            Edit(
                STATES,
                'state["peak_exact"], valuation, limits, floor=state["peak_floor_exact"]\n',
                'state["peak_exact"], valuation, limits, floor=None\n',
            ),
        ),
    ),
    Mutant(
        "ignorar el heartbeat del watchdog",
        "G10",
        (
            Edit(
                STATES,
                "    if heartbeat is None or at - heartbeat >= WATCHDOG_LIMIT:\n",
                "    if heartbeat is None:\n",
            ),
        ),
    ),
    Mutant(
        "repetir los efectos de transición en cada evaluación",
        "G12",
        (
            Edit(
                STATES,
                "    before, after = set(previous.active_blocks), set(blocks_now)\n",
                "    before, after = set(), set(blocks_now)\n",
            ),
        ),
    ),
    Mutant(
        "omitir la alerta de liquidación",
        "G13",
        (
            Edit(
                STATES,
                "    for position_id in sorted(set(failing)"
                " - set(previous.liquidation_failing)):\n",
                "    for position_id in ():\n",
            ),
        ),
    ),
    Mutant(
        "omitir la caducidad",
        "G14",
        (Edit(STATES, "    for reservation in expired:\n", "    for reservation in ():\n"),),
    ),
    Mutant(
        "rechazar todas las entradas que no se reducen",
        "G15",
        (
            Edit(
                GATE,
                '    result: Result = "reducida" if candidate_b2 < candidate_dm else "aprobada"\n',
                "    if candidate_b2 == candidate_dm:\n"
                '        return _reject(intent, "sin_capacidad_b2", evaluation, **record)\n'
                '    result: Result = "reducida" if candidate_b2 < candidate_dm else "aprobada"\n',
            ),
        ),
    ),
    Mutant(
        "omitir la parada general",
        "G16",
        (
            Edit(
                STATES,
                "    if (not foto.health.invariants_ok or foto.account.deficit > 0) and state[\n",
                "    if False and state[\n",
            ),
        ),
    ),
    Mutant(
        "no levantar un bloqueo transitorio al desaparecer su causa",
        "G16",
        (
            Edit(
                STATES,
                "    if heartbeat is None or at - heartbeat >= WATCHDOG_LIMIT:\n",
                "    if heartbeat is None or at - heartbeat >= WATCHDOG_LIMIT or (\n"
                '        "sin_watchdog" in previous.active_blocks\n    ):\n',
            ),
        ),
    ),
    Mutant(
        "aprobar una segunda entrada con una reserva vigente",
        "G17",
        (
            Edit(
                STATES,
                "    reserved = {r.symbol for r in foto.reservations"
                ' if r.kind == "entrada" and r.expires_at > at}\n',
                "    reserved: set[str] = set()\n",
            ),
        ),
    ),
)

RULES = re.compile(r"AssertionError: (G\d+(?:, G\d+)*) \| (.*)")
GENERATE = re.compile(r"(\d+) passing, (\d+) failing")
SUMMARY = re.compile(r"(\d+) failed")


def _detail(stdout: str) -> tuple[list[str], str]:
    """The rules of the first failure shown, and its first detail; else the first error line."""
    for line in stdout.splitlines():
        found = RULES.search(line)
        if found:
            return found.group(1).split(", "), found.group(2).strip()[:110]
    error = next(
        (line[1:].strip()[:150] for line in stdout.splitlines() if line.startswith("E ")), ""
    )
    return [], error


def _measure(selection: list[str], examples: int, stats: bool) -> tuple[str, list[str], str, str]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)  # no example of another mutant
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        KBOT_GATE_EXAMPLES=str(examples),
        KBOT_GATE_SHRINK="0",
    )
    extra = ["--hypothesis-show-statistics"] if stats else []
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
            *extra,
            *selection,
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    outcome = {0: "ESCAPA", 1: "CAZADO"}.get(done.returncode, "ERROR")
    rules, detail = _detail(done.stdout)
    if outcome == "ERROR":
        detail = f"pytest terminó con {done.returncode}: {detail}"
    reach = ""
    if stats:
        generate = GENERATE.search(done.stdout)
        if generate and outcome == "CAZADO":
            reach = f"en el ejemplo {int(generate.group(1)) + 1}"
    else:
        failed = SUMMARY.search(done.stdout)
        if failed:
            reach = f"{failed.group(1)} trazas"
    return outcome, rules, detail, reach


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--examples", type=int, default=300)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--how", default="fijas,azar")
    args = parser.parse_args(argv)
    hows = set(args.how.split(","))
    runs = {
        "fijas": ([TEST, "-k", "not TestGateStates"], False),
        "azar": ([TEST, "-k", "TestGateStates"], True),
    }
    escaped = errors = 0  # mutants that no measure catches; measures that measured nothing
    for mutant in MUTANTS:
        if args.only and not any(o in mutant.label or o == mutant.rule for o in args.only):
            continue
        originals = {edit.path: edit.path.read_bytes() for edit in mutant.edits}
        texts = {path: data.decode("utf-8") for path, data in originals.items()}
        for edit in mutant.edits:
            if texts[edit.path].count(edit.old) != 1:
                print(f"NO SE APLICA  {mutant.label}: el texto que muta no está una sola vez")
                return 2
            texts[edit.path] = texts[edit.path].replace(edit.old, edit.new)
        try:
            for path, text in texts.items():
                path.write_bytes(text.encode("utf-8"))
            measured = caught_by_any = False
            for how, (selection, stats) in runs.items():
                if how not in hows:
                    continue
                times = args.repeat if how == "azar" else 1
                outcomes = []
                for n in range(times):
                    outcome, rules, detail, reach = _measure(selection, args.examples, stats)
                    outcomes.append(outcome)
                    where = how if times == 1 else f"{how} {n + 1}/{times}"
                    if rules:
                        mark = "con su regla" if mutant.rule in rules else f"sin {mutant.rule}"
                        found = f"{', '.join(rules)} ({mark}) {reach}: {detail}"
                    else:
                        found = detail
                    print(
                        f"{outcome}  {where:8} {mutant.rule:4} {mutant.label}  {found}", flush=True
                    )
                if "ERROR" in outcomes:
                    errors += 1
                    continue
                measured = True
                caught_by_any = caught_by_any or all(o == "CAZADO" for o in outcomes)
            escaped += measured and not caught_by_any
        finally:
            for path, data in originals.items():
                path.write_bytes(data)
    if errors:
        return 2
    return 1 if escaped else 0


if __name__ == "__main__":
    raise SystemExit(main())
