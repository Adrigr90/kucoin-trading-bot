"""Mutation testing of the feed in the recorder (F5-E3c, 02 §7.3.9): it puts back, one at a
time, the bugs of rules R1 to R6 in ``kbot.ingest.alimento``, and checks that the tests catch
each one by its rule.

The classification is the one of ``tools/mutantes_riesgo.py`` (F4E3-22), with rules R: every
cause of every failing test must be an ``AssertionError`` whose message starts with
``R<n> | ``; any other cause measures nothing. Two measures, each on a clean Hypothesis
database:

* ``fijas``: the fixed cases (``tests/unit/ingest/test_alimento.py``);
* ``azar``: the fault model (``tests/unit/ingest/test_alimento_averias.py``), ``--repeat``
  times, without shrinking.

A mutant is caught if the fixed cases catch it with its own rule, or if every repetition of
the search catches it by some rule R. It ends with 2 if any measure measured nothing or the
options measure nothing, with 1 if a mutant escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_alimento [--examples N] [--repeat N] [--only TEXT ...]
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
FEED = REPO / "src" / "kbot" / "ingest" / "alimento.py"
FIXED = ["tests/unit/ingest/test_alimento.py"]
SEARCH = ["tests/unit/ingest/test_alimento_averias.py"]
RULES_R = re.compile(r"^(R\d+(?:, R\d+)*) \| (.*)")


def _m(label: str, rule: str, old: str, new: str) -> Mutant:
    return Mutant(label, rule, (Edit(FEED, old, new),))


MUTANTS = [
    # R1, the seal and the mark
    _m(
        "R1 la marca adelanta un segundo a la frontera",
        "R1",
        "        sealed = _second(min(self._frontera.values()))",
        "        sealed = _second(min(self._frontera.values())) + SEGUNDO",
    ),
    _m(
        "R1 sella con la frontera más adelantada",
        "R1",
        "        sealed = _second(min(self._frontera.values()))",
        "        sealed = _second(max(self._frontera.values()))",
    ),
    _m(
        "R1 sella sin la frontera de todos los mercados",
        "R1",
        "        if any(m not in self._frontera for m in self._markets):\n            return",
        "        if not self._frontera:\n            return",
    ),
    _m(
        "R1 una fila del segundo de la marca entra en el lote",
        "R1",
        "(now if row.recibido < sealed else later)",
        "(now if row.recibido <= sealed else later)",
    ),
    _m(
        "R1 graba lo recibido antes del arranque",
        "R1",
        "        if fila.recibido < self.arranque:\n            return\n",
        "",
    ),
    _m(
        "R1 acepta una fila por detrás de su frontera",
        "R1",
        "        if frontier is not None and fila.recibido < frontier:",
        "        if frontier is not None and fila.recibido < frontier - timedelta(days=1):",
    ),
    _m(
        "R1 un arranque a mitad de segundo",
        "R1",
        "        if arranque != _second(arranque):",
        "        if arranque < _second(arranque):",
    ),
    _m(
        "R1 acepta una profundidad que la base rechaza",
        "R1",
        "DEPTHS = (5, 50)",
        "DEPTHS = (1, 5, 50)",
    ),
    _m(
        "R1 acepta una desconexión detectada antes de empezar",
        "R1",
        "        _require(self.started_at <= self.recibido, "
        '"a disconnection detected before it began")\n',
        "",
    ),
    _m(
        "R1 acepta un importe que la base rechaza",
        "R1",
        '        _amount(self.price, "the price of a trade")\n',
        "",
    ),
    # R2, the selection
    _m(
        "R2 el primer libro válido del segundo",
        "R2",
        "            last_book[(row.market, row.symbol, row.depth, _second(row.recibido))] = i",
        "            last_book.setdefault("
        "(row.market, row.symbol, row.depth, _second(row.recibido)), i)",
    ),
    _m(
        "R2 la primera prueba del segundo",
        "R2",
        "            last_proof[(row.market, _second(row.recibido))] = i",
        "            last_proof.setdefault((row.market, _second(row.recibido)), i)",
    ),
    _m(
        "R2 el libro sin su profundidad",
        "R2",
        "            last_book[(row.market, row.symbol, row.depth, _second(row.recibido))] = i",
        "            last_book[(row.market, row.symbol, 0, _second(row.recibido))] = i",
    ),
    _m(
        "R2 la prueba sin su conexión",
        "R2",
        "            last_proof[(row.market, _second(row.recibido))] = i",
        '            last_proof[("", _second(row.recibido))] = i',
    ),
    _m(
        "R2 el libro inválido compite con el válido",
        "R2",
        "        if isinstance(row, Libro) and row.valido:\n            last_book",
        "        if isinstance(row, Libro):\n            last_book",
    ),
    _m(
        "R2 el libro de otro instrumento en el mismo segundo",
        "R2",
        "            last_book[(row.market, row.symbol, row.depth, _second(row.recibido))] = i",
        '            last_book[(row.market, "", row.depth, _second(row.recibido))] = i',
    ),
    # R3, what is covered
    _m(
        "R3 graba los instrumentos sin cubrir",
        "R3",
        "            if key in self._cubiertos:\n                self._listas.append(row)",
        "            if True:\n                self._listas.append(row)",
    ),
    _m(
        "R3 sin las pruebas ni las desconexiones",
        "R3",
        "            if isinstance(row, Prueba | Desconexion):\n"
        "                self._listas.append(row)",
        "            if isinstance(row, Prueba | Desconexion):\n                pass",
    ),
    # R4, the alta
    _m(
        "R4 el alta sin las filas de su anillo",
        "R4",
        "                rows += ring\n",
        "",
    ),
    _m(
        "R4 el alta antes de la última reconexión",
        "R4",
        "                floor = max(self.arranque, self._reconexion[alta.market])",
        "                floor = self.arranque",
    ),
    _m(
        "R4 un anillo de 240 s",
        "R4",
        "ANILLO = timedelta(seconds=120)",
        "ANILLO = timedelta(seconds=240)",
    ),
    _m(
        "R4 el alta con el grabador parado se abre",
        "R4",
        "            if alta.recorded_at < self.arranque:",
        "            if alta.recorded_at < self.arranque - ANILLO:",
    ),
    _m(
        "R4 una segunda respuesta a la misma alta",
        "R4",
        "            if alta.interest_id not in self._respondidas and alta not in self._nuevas:",
        "            if alta not in self._nuevas:",
    ),
    _m(
        "R4 la segunda alta reabre la cobertura",
        "R4",
        "            if covered is None:\n                floor",
        "            if True:\n                floor",
    ),
    Mutant(
        "R4 el alta sin datos se abre en la marca",
        "R4",
        (
            Edit(
                FEED,
                "                if not ring or key in self._esperan:\n"
                "                    answers.append(",
                "                if not ring and key not in self._universo:\n"
                "                    answers.append(",
            ),
            Edit(
                FEED,
                "_Cubierto(desde=ring[0].recibido)",
                "_Cubierto(desde=ring[0].recibido if ring else hasta - SEGUNDO)",
            ),
        ),
    ),
    _m(
        "R4 el alta no promete la profundidad de su instrumento",
        "R4",
        "            l50 = key in self._l50\n",
        "            l50 = False\n",
    ),
    _m(
        "R4 la promesa no pasa de una ejecución a la siguiente",
        "R4",
        "        self._prometen: set[int] = set(prometen)",
        "        self._prometen: set[int] = set()",
    ),
    # R5, the baja
    _m(
        "R5 la primera baja cierra con otra alta abierta",
        "R5",
        "            if not covered.altas:\n                del self._cubiertos[key]",
        "            if len(covered.altas) <= 1:\n"
        "                for other in covered.altas:\n"
        "                    self._altas.pop(other, None)\n"
        "                del self._cubiertos[key]",
    ),
    _m(
        "R5 el cierre en la marca anterior",
        "R5",
        '            answers.append(Respuesta(alta_id, *key, "cerrada", hasta=hasta))',
        "            answers.append("
        'Respuesta(alta_id, *key, "cerrada", hasta=self._marca or hasta))',
    ),
    _m(
        "R5 la nueva alta vuelve a escribir lo escrito",
        "R5",
        "                floor = max(floor, self._escrito.get(key, floor))",
        "                floor = max(floor, floor)",
    ),
    _m(
        "R5 sigue grabando tras el cierre",
        "R5",
        "            if not covered.altas:\n                del self._cubiertos[key]",
        "            if not covered.altas:\n                covered.altas.add(-1)",
    ),
    # R6, the batch
    _m(
        "R6 otro lote antes de escribir el pendiente",
        "R6",
        "        if self._pendiente is not None:\n            return self._pendiente\n",
        "",
    ),
    _m(
        "R6 el intervalo perdido en cada lote",
        "R6",
        "        self._perdido = None\n",
        "",
    ),
    _m(
        "R6 el lote sin su anterior",
        "R6",
        "            previous=self._ultimo or None,",
        "            previous=None,",
    ),
    _m(
        "R6 la huella sin la cabecera",
        "R6",
        "        canonical = head | {",
        "        canonical = {",
    ),
    _m(
        "R6 un lote que no cambia nada",
        "R6",
        "and hasta == self._marca:",
        "and False:",
    ),
    _m(
        "R6 acusa recibo de cualquier lote",
        "R6",
        "        if self._pendiente is None or lote is not self._pendiente:",
        "        if self._pendiente is None:",
    ),
    _m(
        "R6 sin el intervalo perdido tras la ejecución anterior",
        "R6",
        "self._perdido = (marca, arranque) if marca is not None and marca < arranque else None",
        "self._perdido = None",
    ),
    # F5E3C-01, what PostgreSQL can hold (R1); the head of a batch (R6)
    _m(
        "R1 los ceros a la izquierda",
        "R1",
        '_DIGITS = re.compile(r"0|[1-9][0-9]*")',
        '_DIGITS = re.compile(r"[0-9]+")',
    ),
    _m(
        "R1 la hora de una operación sin límite de cifras",
        "R1",
        '_TIME = re.compile(r"0|[1-9][0-9]{0,29}")',
        '_TIME = re.compile(r"0|[1-9][0-9]*")',
    ),
    _m(
        "R1 los dígitos con el $ de Python",
        "R1",
        "    _require(_DIGITS.fullmatch(_text(value, what)) is not None",
        '    _require(re.match(r"^[0-9]+$", _text(value, what)) is not None',
    ),
    _m(
        "R1 el NUL entra en un texto",
        "R1",
        '    _require("\\x00" not in value, f"{what} has no NUL")',
        '    _require(True, f"{what} has no NUL")',
    ),
    _m(
        "R1 un texto que no es UTF-8",
        "R1",
        '        value.encode("utf-8")\n    except',
        '        value.encode("utf-8", "surrogatepass")\n    except',
    ),
    _m(
        "R1 la secuencia de un libro pasa de int8",
        "R1",
        '            _integer(self.sequence, 0, INT8_MAX, "the sequence of a book")',
        '            _integer(self.sequence, 0, 2**64, "the sequence of a book")',
    ),
    _m(
        "R1 una hora sin zona",
        "R1",
        "        return as_utc(value, what)  # type: ignore[arg-type]",
        "        return value if getattr(value, 'tzinfo', 0) is None else as_utc(value, what)",
    ),
    _m(
        "R1 los niveles sin comprobar",
        "R1",
        "            if not (isinstance(text, str) and _is_amount(text)):",
        "            if False:",
    ),
    _m(
        "R1 un nivel mal hecho que se da por bueno",
        "R1",
        "    except AlimentoError:\n        return False\n    return True",
        "    except AlimentoError:\n        return True\n    return True",
    ),
    _m(
        "R6 el último lote fuera de int8",
        "R6",
        '        _integer(ultimo_lote, 0, INT8_MAX, "the last batch written")',
        '        _integer(ultimo_lote, -1, INT8_MAX + 1, "the last batch written")',
    ),
    _m(
        "R6 la marca anterior sin segundo entero",
        "R6",
        '            _require(marca == _second(marca), "the last mark written is a whole second")',
        '            _require(True, "the last mark written is a whole second")',
    ),
    _m(
        "R6 un batch_id después de int8",
        "R6",
        '        _require(self._ultimo < INT8_MAX, "no batch_id is left in int8")',
        '        _require(True, "no batch_id is left in int8")',
    ),
    _m(
        "R6 los recuentos pasan de int4",
        "R6",
        '        _require(most <= INT4_MAX, "the counts of a batch are int4")',
        '        _require(True, "the counts of a batch are int4")',
    ),
    # F5E3C-02, the key of a row is its identity (R2)
    _m(
        "R2 otra fila con la clave de una se descarta",
        "R2",
        "                if seen != fila:\n",
        "                if False:\n",
    ),
    _m(
        "R2 la misma fila se toma dos veces",
        "R2",
        "                return  # the same row again\n            self._claves[key] = fila",
        "                pass\n            self._claves[key] = fila",
    ),
    _m(
        "R2 la clave de un libro sin su profundidad",
        "R2",
        '        return ("libro", fila.market, fila.symbol, fila.depth, fila.recibido, fila.orden)',
        '        return ("libro", fila.market, fila.symbol, fila.recibido, fila.orden)',
    ),
    _m(
        "R2 una desconexión con el inicio de otra",
        "R2",
        "            if last is not None and fila.started_at <= last.started_at:",
        "            if False:",
    ),
    _m(
        "R2 olvida la última desconexión escrita",
        "R2",
        "            self._desconexion[written.market] = written\n",
        "            pass\n",
    ),
    # F5E3C-03, what the hash names never changes (R6)
    _m(
        "R6 los niveles se guardan sin copiar",
        "R6",
        "    return tuple(levels)\n",
        "    return value  # type: ignore[return-value]\n",
    ),
]


def _run(selection: list[str], examples: int) -> tuple[int, str, list[Failure]]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        KBOT_SIM_EXAMPLES=str(examples),
        KBOT_SIM_SHRINK="0",
        KBOT_CAUSAS=name,
    )
    try:
        command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        done = subprocess.run(
            [*command, "-p", "no:randomly", "-p", base.PLUGIN, *selection],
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
    parser.add_argument("--examples", type=int, default=300)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args(argv)
    unmatched = [o for o in args.only if not o or not any(o in m.label for m in MUTANTS)]
    selected = [m for m in MUTANTS if not args.only or any(o in m.label for o in args.only)]
    problems = [
        *([f"--repeat {args.repeat}: al menos 1"] if args.repeat < 1 else []),
        *([f"--examples {args.examples}: al menos 1"] if args.examples < 1 else []),
        *([f"--only: términos vacíos o sin mutante {unmatched}"] if unmatched else []),
        *(["no hay ningún mutante que medir"] if not selected else []),
    ]
    if problems:
        print("NO SE MIDE  " + "; ".join(problems))
        return 2
    base.RULES = RULES_R  # classify() reads the rule pattern from its module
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
                    measure = base.classify(*_run(selection, args.examples), mutant.rule, how)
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
