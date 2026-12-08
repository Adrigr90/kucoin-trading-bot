"""Mutation testing of the state test of F4-E3 (02 §6.10.8): it puts back, one at a time, the 19
bugs the design lists and three more of the first code review (F4E3-17, F4E3-18 and F4E3-21),
and checks that the test catches each one by a rule G.

Each mutant is measured twice, apart, each on a clean Hypothesis database: by the fixed traces
(``test_trace_*``) and by the random search alone (``TestGateStates``), which ``--repeat`` runs
several times, each with its own random draws, without shrinking.

Every failing test of a measure must fail by rules G (``AssertionError: G7, G16 | ...``); a
failure without any (a ``TypeError``, an error collecting the tests, an interruption) measures
nothing (F4E3-22). The outcomes:

* ``CAZADO``: every failure is by rules G, and the mutant's own rule is among them;
* ``OTRA_REGLA``: by rules G, but not its own. In the search it counts as caught, because another
  rule may see the bug first (02 §6.10.12); in the traces it does not, because each trace is
  written for the rule of its mutant;
* ``ESCAPA``: no test fails;
* ``ERROR``: a failure without a rule G, or pytest ended with anything but 0 or 1.

The tool ends with 2 if any measure is an ``ERROR``, with 1 if a mutant escapes both measures or
the traces do not catch it with its own rule, and with 0 otherwise.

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
                # yesterday's E0 is kept and dated at the new cutoff: it meets the invariants
                # of the state (F4E3-17), so only the rules can see it
                '        state["e0_at"] = state["cutoff_at"] if state["e0_exact"] is not None'
                " else None\n"
                '        state["e0_degraded"] = False\n',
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
    Mutant(
        "declarar cumplida siempre la condición de §6.3 (F4E3-21)",
        "G13",
        (
            Edit(
                STATES,
                "        checks.append((position.position_id, check))\n"
                "        if check.holds is not True:\n",
                "        check = liquidation.LiquidationCheck(\n"
                "            True, (), None, None, None, None, None, None, None\n"
                "        )\n"
                "        checks.append((position.position_id, check))\n"
                "        if check.holds is not True:\n",
            ),
        ),
    ),
    Mutant(
        "ignorar la calidad de las entradas de §6.3 (F4E3-18)",
        "G13",
        (Edit(STATES, "        if incomplete:\n", "        if False:\n"),),
    ),
    Mutant(
        "aceptar un estado guardado con referencias futuras (F4E3-17)",
        "G7",
        (
            Edit(
                STATES,
                "    problem = state_problem(estado, at, params)"
                " if isinstance(estado, RiskState) else None\n",
                "    problem = None\n",
            ),
        ),
    ),
)

RULES = re.compile(r"^(G\d+(?:, G\d+)*) \| (.*)")
# the line that names an exception, also inside the tree of an exception group
CAUSE = re.compile(
    r"^(?:E\s+)?[|+\- ]*((?:\w+\.)*(?:\w*(?:Error|Exception|Failure|Interrupt|Exit|Group)"
    r"|Flaky\w*))(?::[ ]?(.*))?$",
    re.MULTILINE,
)
SECTION = re.compile(r"^_{3,} (.+?) _{3,}$", re.MULTILINE)
GENERATE = re.compile(r"(\d+) passing, (\d+) failing")


@dataclass(frozen=True)
class Measure:
    outcome: str
    rules: tuple[str, ...]
    detail: str
    failures: int = 0
    example: int | None = None


def classify(returncode: int, stdout: str, rule: str, how: str) -> Measure:
    """What one pytest run says of a mutant (F4E3-22): each failing test must fail by rules G."""
    if returncode == 0:
        return Measure("ESCAPA", (), "")
    if returncode != 1:
        return Measure("ERROR", (), f"pytest terminó con {returncode}")
    # the failures only: the short summary and the statistics name other tests' messages
    body = stdout
    for end in ("short test summary info", "Hypothesis Statistics"):
        if end in body:
            body = body[: body.index(end)]
    sections = SECTION.split(body)[1:]
    failures = list(zip(sections[0::2], sections[1::2], strict=False))
    if not failures:
        return Measure("ERROR", (), "pytest terminó con 1 sin ningún fallo que leer")
    rules: list[str] = []
    detail = ""
    for name, body in failures:
        # every cause of the failure, also each one of an exception group, nested or not, must
        # be a rule G; a group is only their container (F4E3-22)
        causes = [
            (kind, message or "")
            for kind, message in CAUSE.findall(body)
            if not kind.endswith("Group")
        ]
        if not causes:
            return Measure("ERROR", (), f"{name.strip()} falla sin causa legible")
        for kind, message in causes:
            found = RULES.match(message) if kind == "AssertionError" else None
            if found is None:
                cause = f"{kind}: {message}".strip()
                return Measure("ERROR", (), f"{name.strip()} falla sin regla G: {cause[:110]}")
            rules += [r for r in found.group(1).split(", ") if r not in rules]
            detail = detail or found.group(2).strip()[:110]
    generate = GENERATE.search(stdout) if how == "azar" else None
    example = int(generate.group(1)) + 1 if generate else None
    outcome = "CAZADO" if rule in rules else "OTRA_REGLA"
    return Measure(outcome, tuple(rules), detail, len(failures), example)


def _run(selection: list[str], examples: int, stats: bool) -> tuple[int, str]:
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
    return done.returncode, done.stdout


def _line(how: str, mutant: Mutant, measure: Measure) -> str:
    if measure.rules:
        where = (
            f"en el ejemplo {measure.example}" if measure.example else f"{measure.failures} fallos"
        )
        found = f"{', '.join(measure.rules)} {where}: {measure.detail}"
    else:
        found = measure.detail
    return f"{measure.outcome:10} {how:8} {mutant.rule:4} {mutant.label}  {found}"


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
    # mutants that no measure catches, traces that miss the mutant's own rule, and measures
    # that measured nothing
    escaped = wrong_rule = errors = 0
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
                    measure = classify(*_run(selection, args.examples, stats), mutant.rule, how)
                    outcomes.append(measure.outcome)
                    where = how if times == 1 else f"{how} {n + 1}/{times}"
                    print(_line(where, mutant, measure), flush=True)
                if "ERROR" in outcomes:
                    errors += 1
                    continue
                measured = True
                if how == "fijas":
                    wrong_rule += outcomes == ["OTRA_REGLA"]
                    caught_by_any = caught_by_any or outcomes == ["CAZADO"]
                else:
                    caught_by_any = caught_by_any or all(
                        o in ("CAZADO", "OTRA_REGLA") for o in outcomes
                    )
            escaped += measured and not caught_by_any
        finally:
            for path, data in originals.items():
                path.write_bytes(data)
    if errors:
        return 2
    return 1 if escaped or wrong_rule else 0


if __name__ == "__main__":
    raise SystemExit(main())
