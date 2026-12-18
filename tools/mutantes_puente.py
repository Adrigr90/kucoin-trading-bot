"""Mutation testing of the bridge of F5-E4b (02 §7.4.10): it puts back, one at a time, a bug
against each rule P of the fault model, and checks that the tests catch it by its rule.

The classification is the one of ``tools/mutantes_riesgo.py`` (F4E3-22), with rules P: every
cause of every failing test must be an ``AssertionError`` whose message starts with
``P<n> | ``; any other cause measures nothing. Two measures, each on a clean Hypothesis
database: ``fijas`` (the fixed cases) and ``azar`` (the two fault models, ``--repeat`` times).
A mutant is caught if the fixed cases catch it with its own rule, or if every repetition of
the fault models catches it by some rule P. It ends with 2 if any measure measured nothing,
with 1 if a mutant escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_puente [--repeat N] [--only TEXT ...]
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tools import mutantes_riesgo as base
from tools.mutantes_riesgo import Edit, Failure, Mutant

REPO = Path(__file__).resolve().parents[1]
PUENTE = REPO / "src" / "kbot" / "puente"
SENALES = PUENTE / "senales.py"
RECORRIDO = PUENTE / "recorrido.py"
GESTION = PUENTE / "gestion.py"
FIXED = [
    "tests/unit/puente/test_recorrido.py",
    "tests/unit/puente/test_senales.py",
    "tests/unit/puente/test_gestion.py",
]
SEARCH = [
    "tests/unit/puente/test_senales_averias.py",
    "tests/unit/puente/test_gestion_averias.py",
]
RULES_P = re.compile(r"^(P\d+(?:, P\d+)*) \| (.*)")

MUTANTS = (
    Mutant(
        "1 la decisión tardía que se ejecuta",
        "P1",
        (
            Edit(
                SENALES,
                "        if juicio < e:\n            late =",
                "        if False:\n            late =",
            ),
        ),
    ),
    Mutant(
        "1 la evaluación perdida que se da por tardía",
        "P1",
        (
            Edit(
                SENALES,
                'late = "tarde" if juicio in estado.validas else "no_evaluada"',
                'late = "tarde"',
            ),
        ),
    ),
    Mutant(
        "1 el stop ya atravesado por P_ref que no se filtra",
        "P1",
        (
            Edit(
                SENALES,
                "    if stop <= 0 or not _beyond(d, p_ref, stop):",
                "    if stop <= 0:",
            ),
        ),
    ),
    Mutant(
        "2 el minuto disponible con su fila y no con su estado terminal",
        "P2",
        (
            Edit(
                RECORRIDO,
                "_available(m, max(row.recorded_at, terminal_at[m.candle.open_time]))",
                "_available(m, row.recorded_at)",
            ),
        ),
    ),
    Mutant(
        "2 la caducidad con el último minuto malo y no con el primero",
        "P2",
        (
            Edit(
                RECORRIDO,
                "    known = min(bad) if bad else",
                "    known = max(bad) if bad else",
            ),
        ),
    ),
    Mutant(
        "3 el registro con las señales en el orden en que llegan",
        "P3",
        (
            Edit(
                SENALES,
                "tuple(sorted({s.signal_id for s in lectura.senales}))",
                "tuple(dict.fromkeys(s.signal_id for s in lectura.senales))",
            ),
        ),
    ),
    Mutant(
        "4 la liberación aún no conocida que libera el instrumento",
        "P4",
        (
            Edit(
                SENALES,
                "o.desde <= x and (o.hasta is None or o.hasta > x)",
                "o.desde <= x and (o.hasta is not None and o.hasta > x)",
            ),
        ),
    ),
    Mutant(
        "5 la propuesta más lejana que se acepta",
        "P5",
        (
            Edit(
                GESTION,
                "                        if level > 0 and _beyond(d, level, stop):",
                "                        if level > 0:",
            ),
        ),
    ),
    Mutant(
        "5 la reducción con la última vela y no con el nivel más cercano",
        "P5",
        (
            Edit(
                GESTION,
                "            if c.nivel is not None and _beyond(d, c.nivel, level):",
                "            if c.nivel is not None:",
            ),
        ),
    ),
    Mutant(
        "6 la vela de gestión que se mira dos veces",
        "P6",
        (
            Edit(
                GESTION,
                "            if (tipo, opened) in procesadas:\n                pass\n",
                "            if False:\n                pass\n",
            ),
        ),
    ),
    Mutant(
        "6 la vela de gestión con un minuto pendiente",
        "P6",
        (
            Edit(
                GESTION,
                "            elif missing:\n",
                "            elif False:\n",
            ),
        ),
    ),
    Mutant(
        "6 el segundo cierre de una misma vida",
        "P6",
        (Edit(GESTION, "    if exits and cierre is None:", "    if exits:"),),
    ),
    Mutant(
        "6 el orden canónico con la invalidación antes que el tiempo",
        "P6",
        (
            Edit(
                GESTION,
                '"objetivo_no_representable", "tiempo", "invalidacion")',
                '"objetivo_no_representable", "invalidacion", "tiempo")',
            ),
        ),
    ),
    Mutant(
        "6 el objetivo que se juzga solo después del tick",
        "P6",
        (
            Edit(
                GESTION,
                "        past = not _beyond(d, t * cantidad, nocional)",
                "        past = False and not _beyond(d, t * cantidad, nocional)",
            ),
        ),
    ),
    Mutant(
        "6 la gestión que usa una vela posterior al corte",
        "P6",
        (
            Edit(
                GESTION,
                "    if any(f.recorded_at > corte for f in filas) or",
                "    if False and any(f.recorded_at > corte for f in filas) or",
            ),
        ),
    ),
    Mutant(
        "6 la clave del arrastre con el nivel redondeado",
        "P6",
        (
            Edit(
                GESTION,
                '{exact_text(nivel)}"\n',
                "{exact_text(nivel.quantize(Decimal('0.01')))}\"\n",
            ),
        ),
    ),
    Mutant(
        "6 el P_e de la ficha con el contexto decimal del llamador",
        "P6",
        (
            Edit(
                GESTION,
                "    p_e = float(Fraction(nocional) / Fraction(cantidad))\n",
                "    p_e = float(nocional / cantidad)\n",
            ),
        ),
    ),
    Mutant(
        "6 la gestión que necesita filas para el cierre por tiempo",
        "P6",
        (
            Edit(
                GESTION,
                "    frames = ficha.frames(minutes, downloaded_until=corte) if minutes else None\n",
                "    frames = ficha.frames(minutes, downloaded_until=corte)\n",
            ),
        ),
    ),
    Mutant(
        "2 el recorrido que necesita filas para caducar",
        "P2",
        (Edit(RECORRIDO, "    if not minutes:\n", "    if False:\n"),),
    ),
    Mutant(
        "8 el manifiesto de la gestión sin los minutos pendientes",
        "P8",
        (
            Edit(
                GESTION,
                "                faltan.update(missing)"
                "  # pending: looked at again in a later evaluation\n",
                "                pass\n",
            ),
        ),
    ),
    Mutant(
        "8 el manifiesto de la gestión sin sus estados",
        "P8",
        (Edit(GESTION, "        tuple(sorted(terminal_at.items())),\n", "        (),\n"),),
    ),
)


def _run(selection: list[str]) -> tuple[int, str, list[Failure]]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", KBOT_CAUSAS=name)
    try:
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
                base.PLUGIN,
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
        return done.returncode, done.stdout, base.read_failures(written)
    finally:
        written.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args(argv)
    unmatched = [o for o in args.only if not o or not any(o in m.label for m in MUTANTS)]
    selected = [m for m in MUTANTS if not args.only or any(o in m.label for o in args.only)]
    problems = [
        *([f"--repeat {args.repeat}: al menos 1"] if args.repeat < 1 else []),
        *([f"--only: términos vacíos o sin mutante {unmatched}"] if unmatched else []),
        *(["no hay ningún mutante que medir"] if not selected else []),
    ]
    if problems:
        print("NO SE MIDE  " + "; ".join(problems))
        return 2
    base.RULES = RULES_P  # classify() reads the rule pattern from its module
    runs = {"fijas": FIXED, "azar": SEARCH}
    escaped = errors = 0
    for mutant in selected:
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
            caught = False
            for how, selection in runs.items():
                times = args.repeat if how == "azar" else 1
                outcomes = []
                for n in range(times):
                    measure = base.classify(*_run(selection), mutant.rule, how)
                    outcomes.append(measure.outcome)
                    where = how if times == 1 else f"{how} {n + 1}/{times}"
                    print(base._line(where, mutant, measure), flush=True)
                if "ERROR" in outcomes:
                    errors += 1
                    continue
                if how == "fijas":
                    caught = caught or outcomes == ["CAZADO"]
                else:
                    caught = caught or all(o in ("CAZADO", "OTRA_REGLA") for o in outcomes)
            escaped += not caught
        finally:
            for path, data in originals.items():
                path.write_bytes(data)
    if errors:
        return 2
    return 1 if escaped else 0


if __name__ == "__main__":
    raise SystemExit(main())
