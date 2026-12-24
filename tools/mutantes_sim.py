"""Mutation testing of the simulator of F5-E2a (02 §7.2.10): it puts back, one at a time, the
bugs the design lists, and checks that the tests catch each one by its rule S.

The classification is the one of ``tools/mutantes_riesgo.py`` (F4E3-22), with rules S instead
of G: every cause of every failing test must be an ``AssertionError`` whose message starts with
``S<n> | ``; any other cause measures nothing. A refusal is checked with
``tests.unit.sim.reglas.rechaza``, so a refusal that does not happen, or that happens for
another cause, is a rule too. Two measures, each on a clean Hypothesis database:

* ``fijas``: the fixed cases (``FIXED``);
* ``azar``: the random books and orders against the oracle (``test_lote_propiedades.py``),
  ``--repeat`` times, without shrinking.

A mutant is caught if the fixed cases catch it with its own rule, or if every repetition of
the search catches it by some rule S. The number in each label is the mutant's in §7.2.10.
It ends with 2 if any measure measured nothing or the options measure nothing, with 1 if a
mutant escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test
runs on the same checkout)::

    python -m tools.mutantes_sim [--examples N] [--repeat N] [--only TEXT ...]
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
SIM = REPO / "src" / "kbot" / "sim"
LOTE = SIM / "lote.py"
TIEMPOS = SIM / "tiempos.py"
CLASIFICADOR = SIM / "clasificador.py"
VENTANAS = SIM / "ventanas.py"
MARCA = SIM / "marca.py"
LIBROS = SIM / "libros.py"
ORDEN = SIM / "orden.py"
POSICION = SIM / "posicion.py"
RAMAS = SIM / "ramas.py"
ORDENES = SIM / "ordenes.py"
MOTOR = SIM / "motor.py"
CORRECCION = SIM / "correccion.py"
VIVO = SIM / "vivo.py"
RESULTADO = SIM / "resultado.py"
ALTERNATIVAS = SIM / "alternativas.py"
FIXED = [
    "tests/unit/sim/test_lote.py",
    "tests/unit/sim/test_lote_bordes.py",
    "tests/unit/sim/test_tiempos.py",
    "tests/unit/sim/test_clasificador.py",
    "tests/unit/sim/test_ventanas.py",
    "tests/unit/sim/test_marca.py",
    "tests/unit/sim/test_libros.py",
    "tests/unit/sim/test_orden.py",
    "tests/unit/sim/test_ramas.py",
    "tests/unit/sim/test_ordenes.py",
    "tests/unit/sim/test_motor.py",
    "tests/unit/sim/test_correccion.py",
    "tests/unit/sim/test_vivo.py",
    "tests/unit/sim/test_resultado.py",
    "tests/unit/sim/test_contable.py",
    "tests/unit/sim/test_ramas_vivas.py",
    "tests/unit/sim/test_tardios.py",
    "tests/unit/sim/test_alternativas.py",
    "tests/unit/sim/test_huecos.py",
    "tests/unit/sim/test_gestion.py",
]
HUECOS = "tests/unit/sim/test_huecos.py::"
SEARCH = [
    "tests/unit/sim/test_lote_propiedades.py",
    "tests/unit/sim/test_oraculo_motor.py",
    HUECOS + "test_the_progress_never_goes_back_and_never_skips_an_unresolved_minute",
    HUECOS + "test_the_live_engine_goes_through_any_gap_without_undoing_what_is_settled",
]

MUTANTS = (
    Mutant(
        "2 la entrada parcial que no consume la reserva entera",
        "S3",
        (
            Edit(
                LOTE,
                "    if spent < reserved:\n        events.append(",
                "    if False:\n        events.append(",
            ),
        ),
    ),
    Mutant(
        "3 la salida parcial que pasa el resto a polvo",
        "S7",
        (Edit(LOTE, "    if events and sold == tradeable:\n", "    if events:\n"),),
    ),
    Mutant(
        "9 un parámetro de tiempo ausente tratado como 0",
        "S9",
        (
            Edit(
                TIEMPOS,
                "    for name in NOMBRES:\n"
                "        if conjunto.get(name) is None:\n"
                "            raise ParametroAusente(name)\n"
                "    return Tiempos(**{name: conjunto[name] for name in NOMBRES})\n",
                "    return Tiempos(**{name: conjunto.get(name) or _ZERO for name in NOMBRES})\n",
            ),
        ),
    ),
    Mutant(
        "F5E5A-14 una delta de medio minuto o más",
        "S9",
        (Edit(TIEMPOS, "        if self.delta >= _MEDIO_MINUTO:\n", "        if False:\n"),),
    ),
    Mutant(
        "10 la precedencia cambiada: acotada con un criterio que falla",
        "S11",
        (
            Edit(
                CLASIFICADOR,
                "    if Criterio.FALLA in criterios.all():\n"
                "        return Estado.NO_VERIFICABLE\n"
                "    if Criterio.PARCIAL in criterios.all():\n"
                "        return Estado.ACOTADA\n",
                "    if Criterio.PARCIAL in criterios.all():\n"
                "        return Estado.ACOTADA\n"
                "    if Criterio.FALLA in criterios.all():\n"
                "        return Estado.NO_VERIFICABLE\n",
            ),
        ),
    ),
    Mutant(
        "11 un provisional en las estadísticas",
        "S13",
        (
            Edit(
                CLASIFICADOR,
                "    if clasificacion is None:\n        return None\n",
                "    if clasificacion is None:\n        return Estado.PROVISIONAL\n",
            ),
        ),
    ),
    Mutant(
        "12 una reclasificación a un estado mejor",
        "S12",
        (
            Edit(
                CLASIFICADOR, "        peor(state, anterior.estado_retenido),\n", "        state,\n"
            ),
        ),
    ),
    Mutant(
        "12 la rama asentada que cambia a un resultado mejor",
        "S12",
        (
            Edit(
                CLASIFICADOR,
                "    retained = rama if rama.res <= anterior.rama_retenida.res else"
                " anterior.rama_retenida\n",
                "    retained = rama\n",
            ),
        ),
    ),
    Mutant(
        "14 una salida de Futures que ejecuta más de lo abierto",
        "S2",
        (
            Edit(
                LOTE,
                "        n = min(int(_available(libro, side, level, taken_by)), "
                "open_contracts - closed)\n",
                "        n = int(_available(libro, side, level, taken_by))\n",
            ),
        ),
    ),
    Mutant(
        "15 una venta más allá de lo visible del libro",
        "S4",
        (
            Edit(
                LOTE,
                "        q = min(avail, tradeable - sold)\n",
                "        q = tradeable - sold\n",
            ),
        ),
    ),
    Mutant(
        "19 el polvo traspasado en un nivel que no es el último",
        "S7",
        (
            Edit(
                LOTE,
                "                TINY,\n                bid,\n",
                "                u,\n                bid,\n",
            ),
        ),
    ),
    Mutant(
        "20 la entrada de Spot que no comprueba su financiación",
        "S3",
        (
            Edit(
                LOTE,
                "    q = min(tope, step * floor(bound))\n"
                "    if q > 0 and _q18(q * price, ROUND_HALF_EVEN) > room:\n",
                "    q = tope\n    if False:\n",
            ),
        ),
    ),
    Mutant(
        "20 la entrada de Futures sin la comisión en su financiación",
        "S3",
        (
            Edit(
                LOTE,
                "        return _q18(n * m * price, ROUND_HALF_EVEN) + _q18(n * m * price * rate,"
                " ROUND_CEILING)\n",
                "        return _q18(n * m * price, ROUND_HALF_EVEN)\n",
            ),
        ),
    ),
    Mutant(
        "21 la liquidez que se renueva sin un libro nuevo",
        "S4",
        (
            Edit(
                LOTE,
                "    return level.qty - consumo.get((libro.book_id, side, level.price), ZERO)\n",
                "    return level.qty\n",
            ),
        ),
    ),
    Mutant(
        "25 el peor extremo retenido que mejora",
        "S12",
        (
            Edit(
                CLASIFICADOR,
                "    retained_worst = anterior.peor_retenido\n",
                "    retained_worst = worst_now\n",
            ),
        ),
    ),
    Mutant(
        "27 la espera de liberación fuera del recorrido",
        "S10",
        (
            Edit(
                TIEMPOS,
                "    limite_total = recorrido.cruce + tiempos_.tau_ejec\n",
                "    limite_total = (recorrido.t_lib or recorrido.cruce) + tiempos_.tau_ejec\n",
            ),
        ),
    ),
    Mutant(
        "27 un recorrido abierto publicado como conforme",
        "S10",
        (
            Edit(
                TIEMPOS,
                "True if recorrido.completo else None, (), None)\n",
                "True, (), None)\n",
            ),
        ),
    ),
    Mutant(
        "28 dos eventos de un lote con la misma clave",
        "S1",
        (
            Edit(
                LOTE,
                '    return f"{order}:{disparador}:{number}"\n',
                '    return f"{order}:{disparador}:1"\n',
            ),
        ),
    ),
    Mutant(
        "29 el umbral de polvo igual a minBaseOrderSize",
        "S7",
        (Edit(LOTE, "    return spot.step * k\n", "    return spot.min_base\n"),),
    ),
    Mutant(
        "29 una venta de 0",
        "S2",
        (
            Edit(
                LOTE,
                "        q = min(avail, tradeable - sold)\n        if q <= 0:\n",
                "        q = min(avail, tradeable - sold)\n        if q < 0:\n",
            ),
        ),
    ),
    Mutant(
        "30 el margen de Futures sin cuantizar como el nocional del ledger",
        "S3",
        (
            Edit(
                LOTE,
                "        margin = trace.scale(n * m * level.price, ROUND_HALF_EVEN,"
                ' "margen_futures")\n',
                "        margin = trace.scale(n * m * level.price, ROUND_CEILING,"
                ' "margen_futures")\n',
            ),
        ),
    ),
    Mutant(
        "33 una ventana de descarte con el extremo equivocado (el mínimo de un objetivo largo)",
        "S14",
        (
            Edit(
                VENTANAS,
                "    return Ventana(Serie.LAST, _against(direction, False), t_act, hasta,"
                ' Uso.DESCARTE, "objetivo")\n',
                "    return Ventana(Serie.LAST, _against(direction, True), t_act, hasta,"
                ' Uso.DESCARTE, "objetivo")\n',
            ),
        ),
    ),
    Mutant(
        "37 sin_operaciones_probable que cumple en una ventana",
        "S15",
        (
            Edit(
                VENTANAS,
                '    if minuto.terminal == "sin_operaciones_probable":\n        return'
                " Minuto.ALTERNATIVA\n",
                '    if minuto.terminal == "sin_operaciones_probable":\n        return'
                " Minuto.CUMPLE\n",
            ),
        ),
    ),
    Mutant(
        "propio: un minuto sin asentar clasificado",
        "S16",
        (
            Edit(
                VENTANAS,
                "    if Minuto.ESPERA in seen:  # classified only when every minute is settled"
                " (§7.2.7)\n",
                "    if False:\n",
            ),
        ),
    ),
    Mutant(
        "39 el intento que no es su libro (un contador en vez del disparador)",
        "S1",
        (Edit(LOTE, '    return f"libro:{libro.book_id}"\n', '    return "libro:1"\n'),),
    ),
    Mutant(
        "43 el progreso de un canal que retrocede al callar",
        "S17",
        (
            Edit(
                MARCA,
                "        base = min(t, canal.pruebas[n - 1] + V) - L\n",
                "        base = (t if t <= canal.pruebas[n - 1] + V"
                " else canal.pruebas[n - 1]) - L\n",
            ),
        ),
    ),
    Mutant(
        "5 una observación liberada antes de su disponible_en",
        "S18",
        (
            Edit(
                MARCA,
                "    for t in sorted(c for c in candidates if c >= disponible_en):\n",
                "    for t in sorted(candidates):\n",
            ),
        ),
    ),
    Mutant(
        "5 el valor de un canal periódico usado antes de llegar",
        "S17",
        (
            Edit(
                MARCA,
                "    seen = [tau for tau, disponible in canal.valores if disponible <= t]\n",
                "    seen = [tau for tau, disponible in canal.valores]\n",
            ),
        ),
    ),
    Mutant(
        "la liberación que no espera a que t - L llegue a τ",
        "S18",
        (
            Edit(
                MARCA,
                "    candidates = {disponible_en, tau + L}\n",
                "    candidates = {disponible_en}\n",
            ),
        ),
    ),
    Mutant(
        "4 un libro que no pasó sus comprobaciones usado para ejecutar",
        "S19",
        (Edit(LIBROS, "    if not last.comprobado:\n        return None\n", ""),),
    ),
    Mutant(
        "16 una desconexión conocida después de t_x que cambia la ejecución",
        "S19",
        (
            Edit(
                LIBROS,
                "        if cut.disponible_en <= t_x and"
                " last.disponible_en <= cut.instante <= t_x:\n",
                "        if last.disponible_en <= cut.instante <= t_x:\n",
            ),
        ),
    ),
    Mutant(
        "22 dos marcas no solapadas tomadas como orden demostrado",
        "S20",
        (
            Edit(
                ORDEN,
                "    if a_hi < b_lo:\n        verdicts.add(-1)\n"
                "    elif b_hi < a_lo:\n        verdicts.add(1)\n",
                "    if abs(a.instante - b.instante) > 2 * delta:\n"
                "        verdicts.add(-1 if a.instante < b.instante else 1)\n",
            ),
        ),
    ),
    Mutant(
        "propio: un instante que cruza el minuto, sin orden con nadie",
        "S20",
        (
            Edit(
                ORDEN,
                "    if a_hi < b_lo:\n",
                "    if a_hi < b_lo and a_lo == a_hi and b_lo == b_hi:\n",
            ),
            Edit(
                ORDEN,
                "    elif b_hi < a_lo:\n",
                "    elif b_hi < a_lo and a_lo == a_hi and b_lo == b_hi:\n",
            ),
        ),
    ),
    Mutant(
        "32 una componente de más de B_ramas ramas recortada en vez de quedar sin cota",
        "S20",
        (Edit(ORDEN, "            return None\n", "            return out[:limite]\n"),),
    ),
    Mutant(
        "8 el funding con el signo cambiado",
        "S21",
        (
            Edit(
                POSICION,
                "        exact = memory.direction * tasa",
                "        exact = -memory.direction * tasa",
            ),
        ),
    ),
    Mutant(
        "23 el funding sin cuantizar",
        "S21",
        (Edit(POSICION, "        return exact, paid\n", "        return exact, exact\n"),),
    ),
    Mutant(
        "23 un importe 0 que deja el T_k pendiente",
        "S21",
        (
            Edit(
                POSICION,
                "        return Aplicado(moved, (), (), funding_cero=suceso.instante, redondeos="
                "tuple(trace))\n",
                "        return Aplicado(posicion, (), (), funding_cero=suceso.instante, redondeos="
                "tuple(trace))\n",
            ),
        ),
    ),
    Mutant(
        "31 el estado residual sin los márgenes",
        "S22",
        (
            Edit(
                POSICION,
                "if a.kind not in _FREE and v != 0),",
                "if a.kind not in _FREE | {acc.Kind.FUTURES_MARGIN} and v != 0),",
            ),
        ),
    ),
    Mutant(
        "31 el estado residual sin las órdenes vivas",
        "S22",
        (
            Edit(
                POSICION,
                "    return (*base, memories,"
                " tuple(sorted(posicion.ordenes, key=lambda o: o.id)))\n",
                "    return (*base, memories)\n",
            ),
        ),
    ),
    Mutant(
        "1 la limitada que se ejecuta al tocar su precio",
        "S23",
        (
            Edit(
                ORDENES,
                "    return precio > objetivo if direccion == 1 else precio < objetivo\n",
                "    return precio >= objetivo if direccion == 1 else precio <= objetivo\n",
            ),
        ),
    ),
    Mutant(
        "propio: la supervisión que no mira el último last liberado al empezar",
        "S23",
        (
            Edit(
                ORDENES,
                "            if fresh and stop_atravesado(direccion, nivel, last.precio):\n",
                "            if k > 0 and fresh and stop_atravesado(direccion, nivel,"
                " last.precio):\n",
            ),
        ),
    ),
    Mutant(
        "propio: un libro ya usado que vuelve a dar un intento",
        "S23",
        (
            Edit(
                ORDENES,
                "                and libro.book_id not in usados\n",
                "                and True\n",
            ),
        ),
    ),
    Mutant(
        "6 el stop disparado con el mark",
        "S24",
        (
            Edit(
                MOTOR,
                "    por_op = disparo_stop(ops, t_con0, posicion.direccion, plan.stop, niveles,"
                " plan.frescura)\n",
                "    por_op = disparo_stop(\n"
                "        [Operacion(m.tau, m.valor, 0, m.t_lib, m.t_lib) for m in mercado.marks]"
                " + ops,\n"
                "        t_con0, posicion.direccion, plan.stop, niveles, plan.frescura,\n"
                "    )\n",
            ),
        ),
    ),
    Mutant(
        "propio: el stop que se dispara aunque el sistema ya sepa la posición cerrada",
        "S24",
        (
            Edit(
                MOTOR,
                "        momento = d.instante if d is not None else s.t_d if s is not None else"
                " hasta\n",
                "        momento = t_x0 if d is not None else s.t_d if s is not None else hasta\n",
            ),
        ),
    ),
    Mutant(
        "17 procesado_hasta tomado del progreso de la fuente",
        "S24",
        (
            Edit(
                MOTOR,
                "    w = marca(mercado.canales, hasta, tiempos.L, V)"
                " if mercado.canales else None\n",
                "    w = (\n"
                "        __import__('kbot.sim.marca', fromlist=['progreso']).progreso(\n"
                "            mercado.canales[0], hasta, tiempos.L, V\n"
                "        )\n"
                "        if mercado.canales\n"
                "        else None\n"
                "    )\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-01 el umbral fuera del contexto contable",
        "S8",
        (Edit(LOTE, "@exact\ndef umbral(", "def umbral("),),
    ),
    Mutant(
        "F5E2A-01 la entrada de Spot fuera del contexto contable",
        "S8",
        (Edit(LOTE, "@exact\ndef entrada_spot(", "def entrada_spot("),),
    ),
    Mutant(
        "F5E2A-02 una compra sin coste neto",
        "S5",
        (
            Edit(
                LOTE,
                "        if amount == 0 or fee_base >= q or amount - fee_value <= 0:\n",
                "        if amount == 0 or fee_base >= q:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-03 una venta de importe 0",
        "S5",
        (
            Edit(
                LOTE,
                "        if income == 0:\n            fin = NO_REPRESENTABLE\n            break\n",
                "",
            ),
        ),
    ),
    Mutant(
        "F5E2A-03 una venta que salta el nivel no representable",
        "S5",
        (
            Edit(
                LOTE,
                "        if income == 0:\n            fin = NO_REPRESENTABLE\n            break\n",
                "        if income == 0:\n"
                "            fin = NO_REPRESENTABLE\n"
                "            continue\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-03 la limitada de importe 0",
        "S5",
        (
            Edit(
                POSICION,
                "            if _q18_half_even(q * suceso.precio) == 0:\n",
                "            if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-04 la búsqueda que para en el cociente sin cuantizar",
        "S3",
        (
            Edit(
                LOTE,
                "    bound = (Fraction(room) + HALF_ULP) / ",
                "    bound = Fraction(room) / ",
            ),
        ),
    ),
    Mutant(
        "F5E2A-05 la rama asentada que no empeora con la evidencia",
        "S12",
        (
            Edit(
                CLASIFICADOR,
                "    retained = rama if rama.res <= anterior.rama_retenida.res else"
                " anterior.rama_retenida\n",
                "    retained = anterior.rama_retenida\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-06 F2-V que compara el texto",
        "S16",
        (Edit(VENTANAS, "_precio(pair[0]) == _precio(pair[1])", "pair[0] == pair[1]"),),
    ),
    Mutant(
        "F5E2A-07 la cancelación sin su traza",
        "S3",
        (
            Edit(
                LOTE,
                "ZERO, True, trace, motivo)\n",
                "ZERO, True, (), motivo)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-08 la venta sin el redondeo de lo negociable",
        "S7",
        (
            Edit(
                LOTE,
                "    tradeable = negociable(open_qty, spot, bid, trace.items.append)\n",
                "    tradeable = negociable(open_qty, spot, bid)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-09 la búsqueda de Futures que se queda corta",
        "S3",
        (Edit(LOTE, "            hi = mid - 1\n", "            hi = mid - 2\n"),),
    ),
    Mutant(
        "F5E2A-09 la búsqueda de Futures lineal",
        "S3",
        (
            Edit(
                LOTE,
                "    while lo < hi:\n        mid = (lo + hi + 1) // 2\n",
                "    while lo < hi and cabe(lo + 1):\n        lo += 1\n    while False:\n"
                "        mid = (lo + hi + 1) // 2\n",
            ),
        ),
    ),
    Mutant(
        "18 la vela del minuto de colocación que ejecuta el objetivo",
        "S24",
        (
            Edit(
                ORDENES, "        if v.minuto >= t_act\n", "        if v.minuto + _MINUTO > t_act\n"
            ),
        ),
    ),
    Mutant(
        "la salida precautoria de la vela inicial tratada como cierta",
        "S24",
        (
            Edit(
                MOTOR,
                "            run.sin_cota = True\n        else:",
                "            pass\n        else:",
            ),
        ),
    ),
    Mutant(
        "13 una corrección entre ramas con otro estado residual: toca la posición",
        "S22",
        (
            Edit(
                CORRECCION,
                "    if not corregible(asentada, nueva, vigentes):\n",
                "    if False and not corregible(asentada, nueva, vigentes):\n",
            ),
        ),
    ),
    Mutant(
        "34 una corrección con la diferencia de efectivo, no la de los recursos netos",
        "S22",
        (
            Edit(
                CORRECCION,
                "    if all(value == 0 for value in diffs):\n",
                "    if nueva.book.balance(acc.CASH_FREE) == asentada.book.balance(acc.CASH_FREE):"
                "\n",
            ),
        ),
    ),
    Mutant(
        "40 las diferencias de las cuentas de resultado con el signo de Delta",
        "S22",
        (
            Edit(
                CORRECCION,
                "    diffs = [nueva.book.balance(cuenta) - asentada.book.balance(cuenta) for",
                "    diffs = [asentada.book.balance(cuenta) - nueva.book.balance(cuenta) for",
            ),
        ),
    ),
    Mutant(
        "una corrección que mejora el resultado asentado",
        "S22",
        (Edit(CORRECCION, "    if delta(asentada, nueva) > 0:\n", "    if False:\n"),),
    ),
    Mutant(
        "36 reconciled verdadero con una incertidumbre sin cota",
        "S22",
        (
            Edit(
                VIVO,
                "        return bool(self.pendientes) or not self.cota\n",
                "        return not self.cota\n",
            ),
        ),
    ),
    Mutant(
        "la línea principal asentada antes de su t_con",
        "S24",
        (
            Edit(
                VIVO,
                "    while n < len(linea.asentados) and linea.asentados[n].t_con <= hasta:\n",
                "    while n < len(linea.asentados):\n",
            ),
        ),
    ),
    Mutant(
        "la cota posterior juzgada sin la liquidez consumida de los libros de ahora",
        "S27",
        (
            Edit(
                MOTOR,
                "    vigentes = _vigentes(ctx.mercado, ctx.hasta)\n",
                "    vigentes = frozenset()\n",
            ),
        ),
    ),
    Mutant(
        "24 una serie fuera de las ventanas de la posición haciendo fallar F2-V",
        "S14",
        (
            Edit(
                RESULTADO,
                "    for minute in ventana.minutos():\n",
                "    for minute in sorted("
                "series.last if ventana.serie is Serie.LAST else series.mark):\n",
            ),
        ),
    ),
    Mutant(
        "el rango sin la distancia de cada componente acotada",
        "S11",
        (
            Edit(
                RESULTADO,
                "                gap += r.mejor - r.peor\n",
                "                gap += ZERO\n",
            ),
        ),
    ),
    Mutant(
        "42 un ciclo sin ejecución contado como operación",
        "S13",
        (
            Edit(
                RESULTADO,
                "    return sim.entrada is not None and not sim.entrada.cancelled and",
                "    return sim.entrada is not None or not sim.entrada.cancelled and",
            ),
        ),
    ),
    Mutant(
        "7 la liquidación comprobada después del stop",
        "S21",
        (
            Edit(
                MOTOR,
                "    for item in base:\n        _push(st, item)\n",
                "    for item in base:\n"
                "        if ctx.disparo is not None and isinstance(item.suceso, MarkLiquidacion)"
                " and item.suceso.instante >= ctx.disparo.instante:\n"
                "            continue\n"
                "        _push(st, item)\n",
            ),
        ),
    ),
    Mutant(
        "26 una corrección contra el original: la base no pasa a lo asentado",
        "S22",
        (
            Edit(
                VIVO,
                "        pendientes=frozenset(),\n        revision=numero,\n        base=numero,\n",
                "        pendientes=frozenset(),\n        revision=numero,\n"
                "        base=vivo.base,\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-08 el objetivo de Spot sin la traza de lo negociable",
        "S7",
        (
            Edit(
                POSICION,
                "negociable(posicion.abierto, spot, suceso.precio, trace.append)",
                "negociable(posicion.abierto, spot, suceso.precio)",
            ),
        ),
    ),
    Mutant(
        "F5E2A-08 una rama sin los redondeos de sus sucesos",
        "S7",
        (Edit(RAMAS, "        trace.extend(applied.redondeos)\n", "        pass\n"),),
    ),
    Mutant(
        "F5E2A-10 el suceso asentado con su t_eco, no con su t_con",
        "S24",
        (Edit(MOTOR, "    return replace(suceso, contable=at)\n", "    return suceso\n"),),
    ),
    Mutant(
        "F5E2A-11 un T_k sin su mark o su tasa que se salta",
        "S21",
        (
            Edit(
                MOTOR,
                "        rate, mark = rates.get(t_k), by_tau.get(t_k)\n",
                "        rate, mark = rates.get(t_k), by_tau.get(t_k)\n"
                "        if rate is None or mark is None:\n"
                "            continue\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-12 los datos tardíos hasta el último asentado más delta",
        "S25",
        (
            Edit(
                VIVO,
                'orden_directo(booked, Suceso("dato", _instante(d)), delta) != -1',
                "_instante(d) <= ultimo + delta",
            ),
        ),
    ),
    Mutant(
        "F5E2A-13 el estado residual sin el disparo del stop",
        "S26",
        (
            Edit(
                POSICION,
                "    memories = (posicion.funding_hasta, posicion.stop_disparado)\n",
                "    memories = (posicion.funding_hasta,)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-14 las ramas abiertas que no siguen hasta el horizonte",
        "S27",
        (Edit(MOTOR, "        if not res.acotada and not ctx.rama:\n", "        if False:\n"),),
    ),
    Mutant(
        "F5E2A-15 el rango en el contexto de quien llama",
        "S11",
        (
            Edit(
                RESULTADO,
                "    with accounting():\n        worst = sim.posicion.res\n",
                "    if True:\n        worst = sim.posicion.res\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-16 el redondeo del funding fuera de la traza",
        "S7",
        (
            Edit(
                POSICION,
                'reason="funding", recorder=recorder, publish=False',
                'reason="funding", recorder=None, publish=False',
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 las alternativas de los minutos, siempre sin cota",
        "S28",
        (
            Edit(
                RESULTADO,
                "    con_rango = pedidas <= hechas and all(a.acotada for a in alternativas)\n",
                "    con_rango = False\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 una alternativa acotada sin comparar el estado residual",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "        if estado_residual(alt.posicion, vigentes) != base:\n"
                "            return Alternativa(minute, motivo, False)\n",
                "",
            ),
        ),
    ),
    Mutant(
        "un rango con un criterio que falla (no_verificable, no acotada)",
        "S11",
        (
            Edit(
                RESULTADO,
                "    parcial = Criterio.PARCIAL in criterios.all() and Criterio.FALLA not in "
                "criterios.all()\n",
                "    parcial = Criterio.PARCIAL in criterios.all()\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-12 los datos tardíos con lo que se libera después del paso",
        "S25",
        (
            Edit(
                VIVO,
                "        if desde < _liberado(d) <= hasta\n",
                "        if desde < _liberado(d)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 sin los cambios de minuto de orden_directo",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    known += [minute + k * MINUTE for k in range(-3, 5)]",
                "    known += []",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la firma del intento sin su orden con los sucesos",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "            _como_suceso(ctx, t_x),  # its attempt and the cancellation",
                "            _en_cola(ctx, t_x),  # its attempt and the cancellation",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la firma del objetivo sin su orden con los sucesos",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "            _como_suceso(ctx, op.tau),\n"
                "            _en_cola(ctx, op.t_lib),  # the release of the target\n",
                "            _en_cola(ctx, op.t_lib),  # the release of the target\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 los cortes de la liberación sin la decisión ni el intento",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    desde_lib = (ZERO_TIME, q, q + lam, c)\n",
                "    desde_lib = (ZERO_TIME, c)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la versión liberada al recibirla, sin los canales",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    if not canales:\n        return (recibida,)\n",
                "    if True:\n        return (recibida,)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 sin la recepción como prueba de vida del last",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "        _t_lib(tau, recibida, _con_prueba(canales, recibida), L, V),\n",
                "        _t_lib(tau, recibida, canales, L, V),\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la firma del objetivo sin su confirmación",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "            _en_cola(ctx, op.t_lib + c),  # its confirmation: the closing known"
                " (_disparada)\n",
                "",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 sin los cortes de los canales",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    return tau | marca_tau, rec | marca_rec\n",
                "    return tau, rec\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la liberación del last sin su prueba de vida",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "            out.append(max(tau + L, canal.pruebas[i]))\n",
                "            out.append(tau + L)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 la recepción más temprana de cada clase",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "            recibida = min(d_hi, tau + L)\n",
                "            recibida = max(d_lo, tau)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 el contexto sin las liberaciones hasta el paso",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "        hi = max(hi, hasta + (hi - minute - MINUTE))\n",
                "        hi = hi\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-20 una versión propia abierta, acotada",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "        if not alt.posicion.cerrada and _actua(alt, supuestos):\n",
                "        if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-20 el disparo propio sin actuar",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    if isinstance(sim.disparo, Disparo) and sim.disparo.operacion in ops:\n"
                "        return True\n",
                "",
            ),
        ),
    ),
    Mutant(
        "F5E2A-20 el objetivo propio sin actuar",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                '    return any(ids & set(a.suceso.split("+")) for a in sim.asentados)\n',
                "    return False\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-19 el libro de la entrada, el primero del consumo",
        "S11",
        (
            Edit(
                MOTOR,
                "    return lote, libro.book_id if lote.taken > 0 else None",
                "    return lote, next(iter(lote.consumo), (None,))[0]",
            ),
        ),
    ),
    Mutant(
        "F5E2A-18 un resultado provisional clasificado",
        "S11",
        (
            Edit(
                RESULTADO,
                "    if reason is not None:\n"
                '        raise SinClasificar(f"provisional: {reason}")\n',
                "",
            ),
        ),
    ),
    # F5-E3: the gaps of the feed (02 §7.3.6).
    Mutant(
        "F5-E3 la marca salta el hueco",
        "S29",
        (
            Edit(
                MARCA,
                "            if hueco.d > t:\n"
                "                break  # not known yet: nothing changes\n",
                "            break\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la marca congelada en a + V - L",
        "S29",
        (
            Edit(
                MARCA,
                "            frozen = min(hueco.d, hueco.a + V) - L\n",
                "            frozen = hueco.a + V - L\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 un minuto del hueco resuelto saltando otro",
        "S29",
        (
            Edit(
                MARCA,
                "        while minute in released and (last is None or minute <= last):\n",
                "        while (minute in released or minute + MINUTO in released) and (\n"
                "            last is None or minute <= last\n"
                "        ):\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la vela del relleno sin el plazo de 24 h",
        "S29",
        (Edit(MARCA, "disponible <= t and admitida(m, disponible)", "disponible <= t"),),
    ),
    Mutant(
        "F5-E3 el hueco resuelto sin el minuto de r",
        "S29",
        (Edit(MARCA, "            and (end > last)\n", "            and (end >= last)\n"),),
    ),
    Mutant(
        "F5-E3 las operaciones de un minuto de vela",
        "S30",
        (
            Edit(
                MOTOR,
                "        [o for o in ops if (d := de_vela.get(_floor_minute(o.tau))) is None"
                " or o.t_lib <= d],\n",
                "        ops,\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 las velas fuera de los minutos del hueco",
        "S30",
        (
            Edit(
                MOTOR,
                "        [v for v in velas if v.minuto in de_vela and admitida(v.minuto,"
                " v.disponible_en)],\n",
                "        velas,\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 lo procesado antes de d deshecho",
        "S30",
        (
            Edit(
                MOTOR,
                "(d := de_vela.get(_floor_minute(o.tau))) is None or o.t_lib <= d",
                "_floor_minute(o.tau) not in de_vela",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la operación liberada justo en d descartada",
        "S30",
        (Edit(MOTOR, "is None or o.t_lib <= d],", "is None or o.t_lib < d],"),),
    ),
    Mutant(
        "F5-E3 el minuto con la d de su último hueco",
        "S30",
        (
            Edit(
                MOTOR,
                "minutes[minute] = min(minutes.get(minute, hueco.d), hueco.d)",
                "minutes[minute] = max(minutes.get(minute, hueco.d), hueco.d)",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la vela del hueco liberada antes de d",
        "S30",
        (Edit(MOTOR, "    _velas_de_hueco(velas, de_vela)\n", ""),),
    ),
    Mutant(
        "F5-E3 el hueco antes de conocerlo",
        "S30",
        (Edit(MOTOR, "            if hueco.d > hasta:\n                continue\n", ""),),
    ),
    Mutant(
        "F5-E3 el disparo de la vela antes que el de la operación",
        "S30",
        (
            Edit(
                MOTOR,
                "    disparo = min(candidatos, key=lambda d: (d.instante, d.cruce))"
                " if candidatos else None\n",
                "    disparo = candidatos[-1] if candidatos else None\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 el objetivo de la vela aunque la operación cruce antes",
        "S30",
        (
            Edit(
                MOTOR,
                "    if plan.objetivo is not None and plan.objetivo_id is not None and crossing"
                " is not None:\n",
                "    elif plan.objetivo is not None and plan.objetivo_id is not None and crossing"
                " is not None:\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 el objetivo por la primera liberación",
        "S30",
        (
            Edit(
                MOTOR,
                "        crossing = cruce_objetivo(ops, t_act, posicion.direccion,"
                " plan.objetivo)\n",
                "        crossing = cruce_objetivo(ops, t_act, posicion.direccion,"
                " plan.objetivo)\n"
                "        if vela is not None and crossing is not None:\n"
                "            if crossing.t_lib <= vela.t_lib:\n"
                "                vela = None\n"
                "            else:\n"
                "                crossing = None\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la vela llegada tras el plazo como fuente",
        "S30",
        (Edit(MOTOR, " and admitida(v.minuto, v.disponible_en)],\n", "],\n"),),
    ),
    Mutant(
        "F5-E3 el plazo sin su instante",
        "S29",
        (
            Edit(
                MARCA,
                "    return disponible_en <= minuto + MINUTO + PLAZO_RELLENO",
                "    return disponible_en < minuto + MINUTO + PLAZO_RELLENO",
            ),
        ),
    ),
    Mutant(
        "F5-E3 la vela llegada tras el plazo en las alternativas",
        "S30",
        (
            Edit(
                ALTERNATIVAS,
                "if v.minuto == minute and (de_vela is None or admitida(v.minuto,"
                " v.disponible_en))",
                "if v.minuto == minute",
            ),
        ),
    ),
    Mutant(
        "F5-E3 sin operaciones, todas las velas",
        "S30",
        (
            Edit(
                MOTOR,
                "    if mercado.solo_velas:\n        return None\n",
                "    if mercado.solo_velas or (mercado.velas and not mercado.operaciones):\n"
                "        return None\n",
            ),
        ),
    ),
    Mutant(
        "F5-E3 velas sin hueco ni reproducción de velas",
        "S30",
        (
            Edit(
                MOTOR,
                "        not mercado.solo_velas\n        and mercado.velas\n",
                "        False\n",
            ),
        ),
    ),
    Mutant(
        "E4a-1 el nivel del stop que vale antes de su consumo",
        "S31",
        (
            Edit(
                MOTOR,
                "    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)\n",
                "    niveles = tuple((t_con0, n.nivel) for n in plan.stops if n.desde <= hasta)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-2 el último last que vale al consumir el nivel aunque no sea fresco",
        "S31",
        (Edit(ORDENES, "            fresh = k == 0 or (", "            fresh = True or ("),),
    ),
    Mutant(
        "E4a-3 el nivel nuevo que no mira el último last al consumirlo",
        "S31",
        (
            Edit(
                ORDENES,
                "            if fresh and stop_atravesado(direccion, nivel, last.precio):\n",
                "            if k == 0 and fresh and stop_atravesado(direccion, nivel,"
                " last.precio):\n",
            ),
        ),
    ),
    Mutant(
        "E4a-4 el stop anterior que no ve lo liberado justo en el consumo",
        "S31",
        (
            Edit(
                ORDENES,
                "(fin is not None and op.t_lib > fin)",
                "(fin is not None and op.t_lib >= fin)",
            ),
        ),
    ),
    Mutant(
        "E4a-5 el nivel nuevo que deshace un stop ya disparado",
        "S31",
        (
            Edit(
                POSICION,
                '            supervised = orden.tipo == "stop" and orden.estado == "supervisado"\n',
                '            supervised = orden.tipo == "stop"\n',
            ),
        ),
    ),
    Mutant(
        "E4a-6 el nivel que juzga las velas desde el inicio de la supervisión",
        "S31",
        (
            Edit(
                ORDENES,
                "                velas,\n                desde,\n                tramos[k + 1][0]",
                "                velas,\n                inicio,\n                tramos[k + 1][0]",
            ),
        ),
    ),
    Mutant(
        "E4a-7 el cierre que actúa en su tau_c, sin lambda",
        "S32",
        (
            Edit(
                MOTOR,
                "        stop, t_d, conocida = s.id, s.t_d, s.t_d\n",
                "        stop, t_d, conocida = s.id, s.t_d - lam, s.t_d\n",
            ),
        ),
    ),
    Mutant(
        "E4a-8 el empate entre el stop y el cierre para el cierre",
        "S32",
        (
            Edit(
                MOTOR,
                "disparo.instante <= primera.t_d",
                "disparo.instante < primera.t_d",
            ),
        ),
    ),
    Mutant(
        "E4a-9 el cierre que no termina la supervisión del stop",
        "S32",
        (Edit(MOTOR, "        _push(st, _memoria(ended, True))\n", "        pass\n"),),
    ),
    Mutant(
        "E4a-10 el cierre que no cancela el objetivo",
        "S32",
        (
            Edit(
                MOTOR,
                "    if plan.objetivo_id is not None and t_d <= hasta:\n",
                "    if s is None and plan.objetivo_id is not None and t_d <= hasta:\n",
            ),
        ),
    ),
    Mutant(
        "E4a-11 el cierre que sigue aunque el sistema ya sepa la posición cerrada",
        "S32",
        (
            Edit(
                MOTOR,
                "        momento = d.instante if d is not None else s.t_d if s is not None else"
                " hasta\n",
                "        momento = d.instante if d is not None else t_x0 if s is not None else"
                " hasta\n",
            ),
        ),
    ),
    Mutant(
        "E4a-12 la entrada en el stop que no lo dispara",
        "S33",
        (
            Edit(
                MOTOR,
                "    return nocional <= frontera if direccion == 1 else nocional >= frontera\n",
                "    return nocional < frontera if direccion == 1 else nocional > frontera\n",
            ),
        ),
    ),
    Mutant(
        "E4a-13 P_e con el precio del primer nivel",
        "S33",
        (
            Edit(
                MOTOR,
                "        nocional = sum((precio * q for precio, q in pares), ZERO)\n",
                "        nocional = pares[0][0] * sum((q for _, q in pares), ZERO)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-14 la entrada pasada del stop sin disparo",
        "S33",
        (
            Edit(
                MOTOR,
                "        if media is not None and _pasado(media, posicion.direccion, plan.stop)\n",
                "        if False\n",
            ),
        ),
    ),
    Mutant(
        "E4a-15 el nivel que no se acerca y se acepta",
        "S34",
        (
            Edit(
                MOTOR,
                "        if n.nivel <= 0 or not closer:\n",
                "        if n.nivel <= 0:\n",
            ),
        ),
    ),
    Mutant(
        "E4a-16 el cierre con una causa desconocida que se acepta",
        "S34",
        (
            Edit(
                MOTOR,
                "        if s.causa not in CAUSAS_SALIDA or not s.cantidad > 0:\n",
                "        if not s.cantidad > 0:\n",
            ),
        ),
    ),
    Mutant(
        "E4a-17 el cierre de menos de lo abierto que se acepta",
        "S34",
        (
            Edit(
                MOTOR,
                "        if whole is None or s.cantidad < whole"
                " or (s.cantidad == 0 and whole > 0):\n",
                "        if False:\n",
            ),
        ),
    ),
    Mutant(
        "E4a-18 el nivel consumido después del horizonte que actúa",
        "S31",
        (
            Edit(
                MOTOR,
                "    niveles = tuple((n.desde, n.nivel) for n in plan.stops if n.desde <= hasta)\n",
                "    niveles = tuple((n.desde, n.nivel) for n in plan.stops)\n",
            ),
            Edit(
                MOTOR,
                " if d is not None and d.instante <= hasta\n",
                " if d is not None\n",
            ),
        ),
    ),
    Mutant(
        "E4a-19 el cierre consumido después del horizonte que compite",
        "S32",
        (
            Edit(
                MOTOR,
                "    primera = next((s for s in plan.salidas if s.t_d <= hasta), None)\n",
                "    primera = plan.salidas[0] if plan.salidas else None\n",
            ),
        ),
    ),
    Mutant(
        "E4a-20 el stop que compite con su decisión y no con su instante conocido",
        "S32",
        (
            Edit(
                MOTOR,
                "(primera is None or disparo.instante <= primera.t_d)",
                "(primera is None or disparo.instante + q <= primera.t_d)",
            ),
        ),
    ),
    Mutant(
        "E4a-21 la firma sin los niveles del stop",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "        disparo_stop(ops, t_con0, direccion, plan.stop, _niveles(plan, hasta),"
                " plan.frescura)\n",
                "        disparo_stop(ops, t_con0, direccion, plan.stop)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-22 los cortes sin los consumos del puente",
        "S28",
        (Edit(ALTERNATIVAS, "    known += _consumos(plan, mercado, tiempos, hasta)\n", ""),),
    ),
    Mutant(
        "E4a-23 las versiones solo con el stop inicial",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "                niveles = _niveles_desde(plan, minute, hasta)\n",
                "                niveles = (nivel,)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-24 la ventana del stop que sigue tras el cierre",
        "S32",
        (
            Edit(
                RESULTADO,
                "        stop_end = min(stop_end, next(s.t_d for s in plan.salidas"
                " if s.id == sim.salida))\n",
                "        stop_end = stop_end\n",
            ),
        ),
    ),
    Mutant(
        "E4a-25 el consumo en el instante de la entrada que se rechaza",
        "S34",
        (Edit(MOTOR, "        if s.t_d < antes:\n", "        if s.t_d <= antes:\n"),),
    ),
    Mutant(
        "E4a-26 el cruce juzgado con el nivel vigente, no con el que disparó",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "                crossed = linea.disparo.nivel\n",
                "                crossed = _nivel_en(plan, linea.disparo.instante, hasta)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-27 la cola sin el orden de emisión",
        "S31",
        (
            Edit(
                MOTOR,
                "    key = (item.suceso.instante, item.prioridad, item.emision, item.suceso.id)\n",
                "    key = (item.suceso.instante, item.prioridad, 0, item.suceso.id)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-28 la memoria del disparo después de los niveles de su lectura",
        "S31",
        (
            Edit(
                MOTOR,
                "        prioridad, emision = (_ORDEN, 2 * d.tramo + 1) if tied else (_MEM, 0)\n",
                "        prioridad, emision = (_MEM, 0)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-29 la memoria del disparo antes de su propio nivel",
        "S31",
        (
            Edit(
                MOTOR,
                "        prioridad, emision = (_ORDEN, 2 * d.tramo + 1) if tied else (_MEM, 0)\n",
                "        prioridad, emision = (_ORDEN, 2 * d.tramo - 1) if tied else (_MEM, 0)\n",
            ),
        ),
    ),
    Mutant(
        "E4a-30 el cierre de Spot que debe autorizar también el polvo",
        "S34",
        (
            Edit(
                MOTOR,
                "            return abierto - abierto % posicion.instrumento.step\n",
                "            return abierto\n",
            ),
        ),
    ),
    Mutant(
        "E4a-31 el cierre de Spot que acepta un paso de menos",
        "S34",
        (
            Edit(
                MOTOR,
                "            return abierto - abierto % posicion.instrumento.step\n",
                "            return abierto - abierto % posicion.instrumento.step"
                " - posicion.instrumento.step\n",
            ),
        ),
    ),
    Mutant(
        "E4a-32 el cierre de polvo de Spot que se rechaza",
        "S34",
        (
            Edit(
                MOTOR,
                " or (s.cantidad == 0 and whole > 0):\n",
                " or s.cantidad == 0:\n",
            ),
        ),
    ),
    Mutant(
        "E4a-33 lo vendible con el contexto del llamador",
        "S34",
        (
            Edit(
                MOTOR,
                "        with accounting():  # exact, never the caller's context (F5E4B-06)\n"
                "            return abierto - abierto % posicion.instrumento.step\n",
                "        return abierto - abierto % posicion.instrumento.step\n",
            ),
        ),
    ),
)

RULES_S = re.compile(r"^(S\d+(?:, S\d+)*) \| (.*)")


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
    base.RULES = RULES_S  # classify() reads the rule pattern from its module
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
