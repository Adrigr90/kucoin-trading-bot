"""Mutation testing of the ledger of F5-E1a (02 §5.8.8): it puts back, one at a time, the bugs
the design lists, and checks that the tests catch each one by its rule L.

The classification is the one of ``tools/mutantes_riesgo.py`` (F4E3-22), with rules L instead
of G: every cause of every failing test must be an ``AssertionError`` whose message starts with
``L<n> | ``; any other cause (an ``EntryError`` of the library itself, a ``TypeError``, an
interrupted run) measures nothing. Two measures, each on a clean Hypothesis database:

* ``fijas``: the reference cases and the fixed traces (``test_referencias.py``);
* ``azar``: the random sequences against the oracle (``TestLedger``), ``--repeat`` times,
  without shrinking.

A mutant is caught if the fixed traces catch it with its own rule, or if every repetition of
the search catches it by some rule L. It ends with 2 if any measure measured nothing or the
options measure nothing, with 1 if a mutant escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_ledger [--examples N] [--repeat N] [--only TEXT ...]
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
LEDGER = REPO / "src" / "kbot" / "ledger"
EVENTS_PY = LEDGER / "events.py"
BOOK = LEDGER / "book.py"
MEASURES = LEDGER / "measures.py"
ENTRIES = LEDGER / "entries.py"
RECONCILE = LEDGER / "reconcile.py"
FIXED = "tests/unit/ledger/test_referencias.py"
SEARCH = "tests/unit/ledger/test_propiedades.py::TestLedger"

MUTANTS = (
    Mutant(
        "la dirección ignorada en el resultado de Futures",
        "L10",
        (
            Edit(
                BOOK,
                "        pi = memory.direction * (executed - k_baja)\n",
                "        pi = executed - k_baja\n",
            ),
        ),
    ),
    Mutant(
        "la venta no da de baja el coste de las unidades de la comisión",
        "L10",
        (
            Edit(
                BOOK,
                '            c = d.trace.quotient(held_cost * q_s, q_ab, "coste_baja")\n',
                '            c = d.trace.quotient(held_cost * q, q_ab, "coste_baja")\n',
            ),
        ),
    ),
    Mutant(
        "la comisión en base valorada a otro precio",
        "L10",
        (
            Edit(
                BOOK,
                '        fee_value = d.trace.product(f_b * price, "valor_comision_base")\n'
                "        p = of(ev.position)\n",
                '        fee_value = d.trace.product(f_b * price * 2, "valor_comision_base")\n'
                "        p = of(ev.position)\n",
            ),
        ),
    ),
    Mutant(
        "el déficit cargado solo al margen, sin tocar cash_free",
        "L10",
        (
            Edit(
                BOOK,
                "            taken = min(self.bal(acc.CASH_FREE), shortfall)\n",
                "            taken = ZERO\n",
            ),
        ),
    ),
    Mutant(
        "el déficit restado dos veces en la equity",
        "L10",
        (
            Edit(
                MEASURES,
                "        direct = cash + inventory + margin_and_u + u_total - deficit(book)\n",
                "        direct = cash + inventory + margin_and_u + u_total - 2 * deficit(book)\n",
            ),
        ),
    ),
    Mutant(
        "el residuo no negociable se queda en la posición",
        "L10",
        (
            Edit(
                BOOK,
                "        if residue == 0 or residue >= min_base:\n",
                "        if True:\n",
            ),
        ),
    ),
    Mutant(
        "el resultado con la etiqueta equivocada",
        "L10",
        (
            Edit(
                BOOK,
                "            parts[posting.label.text]"
                " = parts.get(posting.label.text, ZERO) - posting.amount\n",
                '            parts["cuenta"] = parts.get("cuenta", ZERO) - posting.amount\n',
            ),
        ),
    ),
    Mutant(
        "una cuenta cerrada que admite apuntes",
        "L11",
        (
            Edit(
                BOOK,
                "            if posting.account in self.book.closed:\n",
                "            if False:\n",
            ),
        ),
    ),
    Mutant(
        "el contexto por defecto, sin la trampa",
        "L12",
        (
            Edit(
                BOOK,
                "    with accounting():\n        work = _Apply(book, event)\n",
                "    with localcontext():\n        work = _Apply(book, event)\n",
            ),
            Edit(
                BOOK,
                "from fractions import Fraction\n",
                "from decimal import localcontext\nfrom fractions import Fraction\n",
            ),
        ),
    ),
    Mutant(
        "el nocional rehecho al precio del cierre parcial",
        "L10",
        (
            Edit(
                BOOK,
                "                memory, contracts=memory.contracts - ev.contracts,"
                " notional=memory.notional - k_baja\n",
                "                memory,\n"
                "                contracts=memory.contracts - ev.contracts,\n"
                "                notional=(memory.contracts - ev.contracts)"
                " * memory.multiplier * price,\n",
            ),
        ),
    ),
    Mutant(
        "el funding con el signo cambiado",
        "L10",
        (
            Edit(
                BOOK,
                "        d.add(acc.margin(ev.position), -paid, of(ev.position))\n"
                "        d.add(acc.FUNDING, paid, of(ev.position))\n",
                "        d.add(acc.margin(ev.position), paid, of(ev.position))\n"
                "        d.add(acc.FUNDING, -paid, of(ev.position))\n",
            ),
        ),
    ),
    Mutant(
        "ROUND_HALF_EVEN cambiado a hacia arriba en una primitiva",
        "L13",
        (
            Edit(
                BOOK,
                "            value, MAX_SCALE, ROUND_HALF_EVEN, reason=reason,"
                " recorder=events.append, publish=False\n",
                "            value, MAX_SCALE, ROUND_CEILING, reason=reason,"
                " recorder=events.append, publish=False\n",
            ),
        ),
    ),
    Mutant(
        "una traza cambiada: el redondeado en lugar del exacto",
        "L13",
        (
            Edit(
                BOOK,
                "Rounding(reason, exact_text(value), result, STEP_18, ROUND_HALF_EVEN)",
                "Rounding(reason, exact_text(result), result, STEP_18, ROUND_HALF_EVEN)",
            ),
        ),
    ),
    Mutant(
        "la V omitida en el resultado diario",
        "L16",
        (
            Edit(
                MEASURES,
                "                out[(label, day)] = book.res_day.get((label, day), ZERO)"
                " + now - previous\n",
                "                out[(label, day)] = book.res_day.get((label, day), ZERO)\n",
            ),
        ),
    ),
    Mutant(
        "la comisión de salida perdida cuando no hay efectivo",
        "L10",
        (
            Edit(
                BOOK,
                "        d.add(acc.FEES, amount, label)\n"
                "        d.add(acc.CASH_FREE, -taken, label)\n"
                "        d.add(acc.DEFICIT, -(amount - taken), label)\n"
                "        d.deficit = amount - taken\n",
                "        d.add(acc.FEES, taken, label)\n"
                "        d.add(acc.CASH_FREE, -taken, label)\n",
            ),
        ),
    ),
    Mutant(
        "el margen negativo cancelado como resultado en la liquidación",
        "L10",
        (
            Edit(BOOK, "        if rest >= 0:\n", "        if True:\n"),
            Edit(
                ENTRIES,
                "        (K.LIQUIDATION_LOSS, _D, False),\n",
                "        (K.LIQUIDATION_LOSS, _X, False),\n",
            ),
        ),
    ),
    Mutant(
        "un evento de varios asientos aplicado otra vez por cada asiento al reconciliar",
        "L15",
        (
            Edit(
                RECONCILE,
                "        replayed, after = aplicar(book, event)\n",
                "        after = book\n"
                '        for _ in saved["entries"]:\n'
                "            replayed, after = aplicar(after, event)\n",
            ),
        ),
    ),
    Mutant(
        "la marca de incidente quitada en la liquidación con margen negativo",
        "L10",
        (
            Edit(
                BOOK,
                "            d.incident = True  # also when cash pays it all (F5E1-03)\n",
                "",
            ),
        ),
    ),
    Mutant(
        "el tope de la baja parcial quitado",
        "L10",
        (
            Edit(
                BOOK,
                "            if c == held_cost and cost.kind is Kind.SPOT_COST:\n"
                '                c = d.trace.cap(c, held_cost - STEP_18, "coste_baja_tope")\n',
                "",
            ),
        ),
    ),
    Mutant(
        "el tope del nocional quitado",
        "L10",
        (
            Edit(
                BOOK,
                "            if k_baja == memory.notional:"
                "  # contracts stay: keep a notional (F5E1-13)\n"
                "                k_baja = trace.cap(k_baja, memory.notional - STEP_18,"
                ' "nocional_baja_tope")\n',
                "",
            ),
        ),
    ),
    # F5E1A-05: what the oracle did not see in the first round
    Mutant(
        "la reserva aparta el doble de lo pedido",
        "L10",
        (
            Edit(
                BOOK,
                '        amount = _input(ev.amount, "amount")\n'
                "        d.add(acc.CASH_FREE, -amount, of(ev.position))\n",
                '        amount = 2 * _input(ev.amount, "amount")\n'
                "        d.add(acc.CASH_FREE, -amount, of(ev.position))\n",
            ),
        ),
    ),
    Mutant(
        "la traza de un producto con otro paso",
        "L13",
        (
            Edit(
                BOOK,
                "Rounding(reason, exact_text(value), result, STEP_18, ROUND_HALF_EVEN)",
                'Rounding(reason, exact_text(value), result, Decimal("1E-17"), ROUND_HALF_EVEN)',
            ),
        ),
    ),
    Mutant(
        "la traza de un cociente con otra regla",
        "L13",
        (
            Edit(
                BOOK,
                "Rounding(reason, fraction_text(exact), result, STEP_18, ROUND_HALF_EVEN)",
                'Rounding(reason, fraction_text(exact), result, STEP_18, "ROUND_HALF_UP")',
            ),
        ),
    ),
    # The corrections of F5E1A-01 to -04 and -07, undone one at a time
    Mutant(
        "la venta parcial exige un apunte de coste",
        "L10",
        (
            Edit(
                ENTRIES,
                "(K.SPOT_COST, _H, False),  # F5E1A-01",
                "(K.SPOT_COST, _H, True),  # F5E1A-01",
            ),
        ),
    ),
    Mutant(
        "check_entry en el contexto de quien llama",
        "L12",
        (
            Edit(
                ENTRIES,
                "    with accounting():\n        _check_entry(entry)\n",
                "    _check_entry(entry)\n",
            ),
        ),
    ),
    Mutant(
        "el déficit en el contexto de quien llama",
        "L12",
        (
            Edit(
                MEASURES,
                "    with accounting():  # F5E1A-02\n        return -book.balance(acc.DEFICIT)\n",
                "    return -book.balance(acc.DEFICIT)\n",
            ),
        ),
    ),
    Mutant(
        "la bajada de la cantidad de la venta total sin traza",
        "L13",
        (Edit(BOOK, "        if q != floored:", "        if q != floored and False:"),),
    ),
    Mutant(
        "el evento sin comprobar la forma de sus campos",
        "L11",
        (Edit(BOOK, "    _shape(event)\n    with accounting():\n", "    with accounting():\n"),),
    ),
    Mutant(
        "la reconciliación deja escapar un TypeError",
        "L15",
        (
            Edit(
                RECONCILE,
                "except (EntryError, ValueError, KeyError, TypeError) as error:",
                "except (EntryError, ValueError, KeyError) as error:",
            ),
        ),
    ),
    Mutant(
        "la biblioteca publica sus redondeos en el log",
        "L13",
        (
            Edit(
                BOOK,
                "ROUND_HALF_EVEN, reason=reason, recorder=events.append, publish=False",
                "ROUND_HALF_EVEN, reason=reason, recorder=events.append, publish=True",
            ),
        ),
    ),
    Mutant(
        "el instante guardado sin comprobar su tipo",
        "L15",
        (
            Edit(
                EVENTS_PY,
                "    if type(text) is not str:\n"
                '        raise ValueError(f"not an instant: {text!r}")\n',
                "",
            ),
        ),
    ),
    Mutant(
        "la huella deja escapar el error de canonicalización",
        "L15",
        (
            Edit(
                RECONCILE,
                "except (ValueError, KeyError, TypeError) as error:",
                "except (KeyError, TypeError) as error:",
            ),
        ),
    ),
)

RULES_L = re.compile(r"^(L\d+(?:, L\d+)*) \| (.*)")


def _run(selection: list[str], examples: int) -> tuple[int, str, list[Failure]]:
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        KBOT_LEDGER_EXAMPLES=str(examples),
        KBOT_LEDGER_SHRINK="0",
        KBOT_CAUSAS=name,
    )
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
    parser.add_argument("--examples", type=int, default=150)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--only", nargs="*", default=[])
    args = parser.parse_args(argv)
    # F5E1A-06: every term of --only must select a mutant by itself; an empty term would
    # select them all, so it is rejected too, before any file is touched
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
    base.RULES = RULES_L  # classify() reads the rule pattern from its module
    runs = {"fijas": [FIXED], "azar": [SEARCH]}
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
