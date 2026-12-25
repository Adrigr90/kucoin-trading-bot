"""Mutation testing of the bridge (02 §7.4.10 and §7.5.17): it puts back, one at a time, a bug
against each rule P of the fault model, and checks that the tests catch it by its rule.

The classification is the one of ``tools/mutantes_riesgo.py`` (F4E3-22), with rules P: every
cause of every failing test must be an ``AssertionError`` whose message starts with
``P<n> | ``; any other cause measures nothing. Two measures, each on a clean Hypothesis
database: ``fijas`` (the fixed cases) and ``azar`` (the two fault models and the search of
the candle memory, ``--repeat`` times).
A mutant is caught if the fixed cases catch it with its own rule, or if every repetition of
the fault models catches it by some rule P. It ends with 2 if any measure measured nothing,
with 1 if a mutant escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_puente [--repeat N] [--only TEXT ...] [--parte i/n]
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
VELAS = PUENTE / "velas.py"
MEMORIA = "tests/unit/puente/test_velas.py"
BUSQUEDA = f"{MEMORIA}::test_whatever_the_order_the_bridge_is_the_approved_one"
FIXED = [
    "tests/unit/puente/test_recorrido.py",
    "tests/unit/puente/test_senales.py",
    "tests/unit/puente/test_gestion.py",
    MEMORIA,
    f"--deselect={BUSQUEDA}",
]
SEARCH = [
    "tests/unit/puente/test_senales_averias.py",
    "tests/unit/puente/test_gestion_averias.py",
    BUSQUEDA,
]
RULES_P = re.compile(r"^(P\d+(?:, P\d+)*) \| (.*)")

MUTANTS = (
    Mutant(
        "1 la decisión tardía que se ejecuta",
        "P1",
        (
            Edit(
                SENALES,
                ("        if juicio < e:\n            late ="),
                ("        if False:\n            late ="),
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
        (Edit(SENALES, "    if stop <= 0 or not _beyond(d, p_ref, stop):", "    if stop <= 0:"),),
    ),
    Mutant(
        "2 el minuto disponible con su fila y no con su estado terminal",
        "P2",
        (
            Edit(
                VELAS,
                "                at = max(row.recorded_at, estado.recorded_at)\n",
                "                at = row.recorded_at\n",
            ),
        ),
    ),
    Mutant(
        "2 la caducidad con el último minuto malo y no con el primero",
        "P2",
        (
            Edit(
                RECORRIDO,
                "    expiry = min(known) if bad else max(known)\n",
                "    expiry = max(known)\n",
            ),
        ),
    ),
    Mutant(
        "1 la evaluación válida que se olvida antes de tiempo",
        "P1",
        (
            Edit(
                SENALES,
                "frozenset(v for v in estado.validas if v >= limite) | {e}",
                "frozenset({e})",
            ),
        ),
    ),
    Mutant(
        "2 la señal sin resolver que espera siempre",
        "P2",
        (
            Edit(
                SENALES,
                "            if leida.senal.at < limite:  # its time is over",
                "            if False:  # its time is over",
            ),
        ),
    ),
    Mutant(
        "2 la señal que termina sin mirar lo que ya se sabe",
        "P2",
        (
            Edit(
                SENALES,
                "        if walk.decision is None:\n",
                "        if walk.decision is None or leida.senal.at < limite:\n",
            ),
        ),
    ),
    Mutant(
        "2 la señal de antes de la ventana que se lee",
        "P2",
        (
            Edit(
                SENALES,
                "        if leida.senal.at < limite:\n            raise",
                "        if False:\n            raise",
            ),
        ),
    ),
    Mutant(
        "2 el resultado que se olvida antes de tiempo",
        "P2",
        (
            Edit(
                SENALES,
                "{s: t for s, t in terminales.items() if t.d_s >= limite}",
                "{s: t for s, t in terminales.items() if t.d_s >= e}",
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
        "4 la ocupación que se olvida antes de una X que la necesita",
        "P4",
        (
            Edit(
                SENALES,
                "if o.hasta is None or o.hasta > corte)",
                "if o.hasta is None or o.hasta > e)",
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
                ("            if (tipo, opened) in procesadas:\n                pass\n"),
                ("            if False:\n                pass\n"),
            ),
        ),
    ),
    Mutant(
        "6 la vela de gestión con un minuto pendiente",
        "P6",
        (
            Edit(
                GESTION,
                "            elif missing := velas.sin_estado(opened, opened + step):\n",
                "            elif missing := ():\n",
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
        "8 el manifiesto de la gestión sin los minutos pendientes",
        "P8",
        (
            Edit(
                GESTION,
                (
                    "                faltan.update(missing)  # pending: looked at again in a "
                    "later evaluation\n"
                ),
                "                pass\n",
            ),
        ),
    ),
    Mutant(
        "6 las velas leídas hasta otro corte, en la gestión",
        "P6",
        (Edit(GESTION, "    if velas.corte != corte:\n", "    if False:\n"),),
    ),
    Mutant(
        "2 las velas leídas hasta otro corte, en las señales",
        "P2",
        (Edit(SENALES, "        if velas.corte != corte:\n", "        if False:\n"),),
    ),
    Mutant(
        "6 la vela sin ninguna fila que se da por mirada",
        "P6",
        (
            Edit(
                GESTION,
                "            elif frames is None and not velas.con_filas(desde):\n",
                "            elif False:\n",
            ),
        ),
    ),
    Mutant(
        "8 el manifiesto de la gestión sin lo que vieron sus marcos",
        "P8",
        (
            Edit(
                GESTION,
                "        velas.vistas(desde) if comprobadas or sin_precio else None,\n",
                "        None,\n",
            ),
        ),
    ),
    Mutant(
        "8 la huella de los minutos sin sus filas",
        "P8",
        (Edit(VELAS, "*self.estados, *self.filas)", "*self.estados, *self.estados)"),),
    ),
    Mutant(
        "8 lo que vio una lectura, dado en la siguiente",
        "P8",
        (Edit(VELAS, ("        if nuevos:\n            self._vistas = {}\n"), ""),),
    ),
    Mutant(
        "8 la repetición que toma los minutos que faltaban",
        "P8",
        (
            Edit(
                VELAS,
                ("        return not any(a <= minute < b for v in inside for a, b in v.huecos)\n"),
                "        return True\n",
            ),
        ),
    ),
    Mutant(
        "8 la repetición que no compara la huella",
        "P8",
        (Edit(VELAS, "        if velas.vistas(v.desde) != v:\n", "        if False:\n"),),
    ),
    Mutant(
        "9 la ventana desde el día de la vela y no el de D_s",
        "P9",
        (
            Edit(
                VELAS,
                "    return floor_to(senal.at, DIA) - HISTORIA\n",
                "    return floor_to(senal.open_time, DIA) - HISTORIA\n",
            ),
        ),
    ),
    Mutant(
        "9 el estado sin su fila visible que se toma por ausencia",
        "P9",
        (
            Edit(
                VELAS,
                (
                    "            if row is None and estado.candle_state in STATES:\n"
                    "                continue  # its row is not visible yet: still missing\n"
                ),
                "",
            ),
        ),
    ),
    Mutant(
        "9 la fila posterior al corte que se acepta",
        "P9",
        (Edit(VELAS, "            if f.recorded_at > corte:\n", "            if False:\n"),),
    ),
    Mutant(
        "9 el estado posterior al corte que se acepta",
        "P9",
        (Edit(VELAS, "            if estado.recorded_at > corte:\n", "            if False:\n"),),
    ),
    Mutant(
        "9 el corte que vuelve atrás",
        "P9",
        (
            Edit(
                VELAS,
                "        if self._corte is not None and corte < self._corte:\n",
                "        if False:\n",
            ),
        ),
    ),
    Mutant(
        "9 el minuto ya leído que cambia sin avisar",
        "P9",
        (
            Edit(
                VELAS,
                (
                    '                raise VelasError(f"{self.symbol} {minute}: it was read '
                    'otherwise before")\n'
                ),
                "                pass\n",
            ),
        ),
    ),
    Mutant(
        "9 la vela que no se rehace con un minuto tardío",
        "P9",
        (Edit(VELAS, "            self._hechas.pop(start, None)\n", ""),),
    ),
    Mutant(
        "9 los indicadores que no se rehacen con un minuto tardío",
        "P9",
        (
            Edit(
                VELAS,
                ("                self.version += 1  # a late minute of a bar already ended\n"),
                "                pass\n",
            ),
        ),
    ),
    Mutant(
        "9 los indicadores que no se rehacen al terminar una vela",
        "P9",
        (
            Edit(
                VELAS,
                "            self.version += 1  # some bar ended between the two cuts\n",
                "            pass\n",
            ),
        ),
    ),
    Mutant(
        "9 la vela pedida antes de terminar que se queda sin hacer",
        "P9",
        (
            Edit(
                VELAS,
                (
                    "            if start + self.paso > self._velas.corte:\n"
                    "                return None  # it has not ended: nothing to keep yet\n"
                ),
                "",
            ),
        ),
    ),
    Mutant(
        "9 la ventana que ve los días anteriores",
        "P9",
        (
            Edit(
                VELAS,
                ("        point = self._serie.punto(start) if start >= self._desde else None\n"),
                "        point = self._serie.punto(start)\n",
            ),
        ),
    ),
    Mutant(
        "9 el minuto anterior a la ventana",
        "P9",
        (
            Edit(
                VELAS,
                (
                    "        found = self._velas.minutos(minute, minute + MINUTE) if minute "
                    ">= self._desde else []\n"
                ),
                "        found = self._velas.minutos(minute, minute + MINUTE)\n",
            ),
        ),
    ),
    Mutant(
        "9 el multiplicador que cambia sin volver a leer",
        "P9",
        (Edit(VELAS, "        self._dias.clear()\n", ""),),
    ),
    Mutant(
        "9 el multiplicador conocido hasta el cambio",
        "P9",
        (
            Edit(
                VELAS, "            kept[i - 1] = kept[i] = True\n", "            kept[i] = True\n"
            ),
        ),
    ),
    Mutant(
        "9 las observaciones que no fijaban nada, olvidadas",
        "P9",
        (
            Edit(
                VELAS,
                (
                    "        fixed = _que_fijan([self._observadas[t] for t in "
                    "sorted(self._observadas)])\n"
                ),
                (
                    "        seen = {o.observed_at: o for o in (*self._multiplicadores, "
                    "*observaciones)}\n"
                    "        fixed = _que_fijan([seen[t] for t in sorted(seen)])\n"
                ),
            ),
        ),
    ),
    Mutant(
        "9 el día sin terminar que suelta sus minutos",
        "P9",
        (
            Edit(
                VELAS,
                ("            if held.minutos is None or held.faltan or day + DIA > minutos:\n"),
                "            if held.minutos is None or day + DIA > minutos:\n",
            ),
        ),
    ),
    Mutant(
        "9 los minutos que se sueltan sin hacer sus velas",
        "P9",
        (
            Edit(
                VELAS,
                "                    serie.punto(day + i * serie.paso)\n",
                "                    pass\n",
            ),
        ),
    ),
    Mutant(
        "9 el minuto soltado que se da por ausente",
        "P9",
        (
            Edit(
                VELAS,
                (
                    '            raise VelasError(f"{self.market} {self.symbol} {day}: its '
                    'minutes were let go")\n'
                ),
                "            return []\n",
            ),
        ),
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


def _part(text: str) -> tuple[int, int]:
    """``i/n``, with 1 <= i <= n."""
    i, sep, n = text.partition("/")
    if not sep or not i.isdigit() or not n.isdigit() or not 1 <= int(i) <= int(n):
        raise argparse.ArgumentTypeError(f"{text!r}: i/n, con 1 <= i <= n")
    return int(i), int(n)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--parte", type=_part, default=(1, 1), help="i/n: the i-th of n parts")
    args = parser.parse_args(argv)
    unmatched = [o for o in args.only if not o or not any(o in m.label for m in MUTANTS)]
    selected = [m for m in MUTANTS if not args.only or any(o in m.label for o in args.only)]
    i, n_parts = args.parte
    selected = selected[i - 1 :: n_parts]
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
