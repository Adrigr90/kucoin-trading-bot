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
TRABAJO = SIM / "trabajo.py"
CONTEXTO = "tests/unit/sim/test_contexto.py::"
FIXED = [
    "tests/unit/sim/test_lote.py",
    "tests/unit/sim/test_lote_bordes.py",
    "tests/unit/sim/test_tiempos.py",
    "tests/unit/sim/test_clasificador.py",
    "tests/unit/sim/test_ventanas.py",
    "tests/unit/sim/test_marca.py",
    "tests/unit/sim/test_liberador.py",
    "tests/unit/sim/test_libros.py",
    "tests/unit/sim/test_orden.py",
    "tests/unit/sim/test_ramas.py",
    "tests/unit/sim/test_ordenes.py",
    "tests/unit/sim/test_apertura_heredada.py",
    "tests/unit/sim/test_motor.py",
    "tests/unit/sim/test_correccion.py",
    "tests/unit/sim/test_vivo.py",
    "tests/unit/sim/test_resultado.py",
    "tests/unit/sim/test_contable.py",
    "tests/unit/sim/test_contratos_de_un_paso.py",
    "tests/unit/sim/test_ramas_vivas.py",
    "tests/unit/sim/test_tardios.py",
    "tests/unit/sim/test_alternativas.py",
    "tests/unit/sim/test_huecos.py",
    "tests/unit/sim/test_gestion.py",
    "tests/unit/sim/test_alcance.py",
    "tests/unit/sim/test_horizonte.py",
    "tests/unit/sim/test_mundos.py",
    "tests/unit/sim/test_testigos.py",
    "tests/unit/sim/test_trabajo.py",
    "tests/unit/sim/test_intentos.py",
    CONTEXTO + "test_the_worlds_do_not_depend_on_the_context_of_the_caller",
    CONTEXTO + "test_nor_those_of_a_short_one",
    CONTEXTO + "test_the_marks_that_liquidate_do_not_depend_on_it_either",
]
HUECOS = "tests/unit/sim/test_huecos.py::"
SEARCH = [
    "tests/unit/sim/test_lote_propiedades.py",
    "tests/unit/sim/test_oraculo_motor.py",
    HUECOS + "test_the_progress_never_goes_back_and_never_skips_an_unresolved_minute",
    HUECOS + "test_the_live_engine_goes_through_any_gap_without_undoing_what_is_settled",
    "tests/unit/sim/test_todas_las_ordenes.py",
    "tests/unit/sim/test_modelo_base.py",
    "tests/unit/sim/test_lectura_reducida.py",
    "tests/unit/sim/test_realidades.py",
    "tests/unit/sim/test_variantes.py",
    CONTEXTO + "test_no_live_step_depends_on_it",
    "tests/unit/sim/test_acreditados.py",
    "tests/unit/sim/test_descartes.py",
    "tests/unit/sim/test_index_5.py",
    "tests/unit/sim/test_declarados.py",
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
                "        n = min(_contratos(libro, side, level, taken_by, futuros), "
                "open_contracts - closed)\n",
                "        n = _contratos(libro, side, level, taken_by, futuros)\n",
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
        (Edit(LIBROS, "    if last is None or not last.comprobado:\n", "    if last is None:\n"),),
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
                "if a.kind not in out and v != 0),",
                "if a.kind not in out | {acc.Kind.FUTURES_MARGIN} and v != 0),",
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
        "propio: una vela de Kraken cuya apertura cuenta como operación",
        "KS3",
        (
            Edit(
                ORDENES,
                "    if vela.apertura is not None and not"
                " objetivo_atravesado(direccion, vela.apertura, extreme):\n",
                "    if False:\n",
            ),
        ),
    ),
    Mutant(
        "propio: una vela de Kraken solo vale si abre antes del objetivo",
        "KS3",
        (
            Edit(
                ORDENES,
                "    if vela.apertura is not None and not"
                " objetivo_atravesado(direccion, vela.apertura, extreme):\n",
                "    if vela.apertura is not None and"
                " objetivo_atravesado(direccion, objetivo, vela.apertura):\n",
            ),
        ),
    ),
    Mutant(
        "propio: una versión de un minuto pierde la apertura de su vela",
        "KS3",
        (
            Edit(
                ALTERNATIVAS,
                "            inherited = vela.apertura if vela is not None else None\n",
                "            inherited = None\n",
            ),
        ),
    ),
    Mutant(
        "propio: una versión dice que cruza sin mirar la apertura",
        "KS3",
        (
            Edit(
                ALTERNATIVAS,
                '                    if motivo == "stop"\n',
                "                    if True\n",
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
                ORDENES,
                "if v.minuto >= t_act and vela_atraviesa(direccion, objetivo, v)]\n",
                "if v.minuto + _MINUTO > t_act and vela_atraviesa(direccion, objetivo, v)]\n",
            ),
        ),
    ),
    Mutant(
        "la salida precautoria de la vela inicial tratada como cierta",
        "S24",
        (
            Edit(
                MOTOR,
                "        if fijado is not None or not isinstance(d, DisparoVela) or"
                " not d.precautoria:\n"
                "            break\n",
                "        if True:\n            break\n",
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
                "nueva.book.balance(cuenta) - asentada.book.balance(cuenta) - hecho",
                "asentada.book.balance(cuenta) - nueva.book.balance(cuenta) - hecho",
            ),
        ),
    ),
    Mutant(
        "una corrección que mejora el resultado asentado",
        "S22",
        (Edit(CORRECCION, "    if delta(asentada, nueva, previas) > 0:\n", "    if False:\n"),),
    ),
    Mutant(
        "36 reconciled verdadero con una incertidumbre sin cota",
        "S39",
        (
            Edit(
                VIVO,
                "    bloqueada = not cota or (distinta and not comparable)\n",
                "    bloqueada = distinta and not comparable\n",
            ),
        ),
    ),
    Mutant(
        "la línea principal asentada antes de su t_con",
        "S24",
        (Edit(VIVO, "    visto = hasta - c.tiempos.c\n", "    visto = hasta\n"),),
    ),
    Mutant(
        "la cota posterior juzgada sin la liquidez consumida de los libros de ahora",
        "S27",
        (
            Edit(
                MOTOR,
                "    vigentes = libros_vigentes(ctx.mercado.libros, ctx.hasta)\n",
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
                "        return worst + sim.distancia, worst\n",
                "        return worst, worst\n",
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
        (Edit(VIVO, "base=numero, corregidos=moved)", "corregidos=moved)"),),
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
        (
            Edit(
                RAMAS,
                "    trace = tuple(r for s in steps for r in s.redondeos)\n",
                "    trace = ()\n",
            ),
        ),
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
                "        tasa = rate.tasa if rate is not None else None\n",
                "        if rate is None or mark is None:\n"
                "            continue\n"
                "        tasa = rate.tasa if rate is not None else None\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C un mark anterior a lo asentado, que el paso siguiente mete",
        "S38",
        (
            Edit(
                MOTOR,
                "        if fijos.ultimo is not None and m.tau < fijos.ultimo:\n",
                "        if fijos.ultimo is not None and m.tau < m.tau:\n",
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
                "    con_rango = not pedidas or (mundos is not None and pedidas <="
                " mundos.dudosos)\n",
                "    con_rango = not pedidas\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 una alternativa acotada sin comparar el estado residual",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    if estado_residual(linea.posicion, vigentes) != residual:\n"
                '        raise _SinCota(f"{where}: another residual state")\n',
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
        "F5E2C dos líneas con otros efectos y el mismo estado, iguales",
        "S22",
        (
            Edit(
                VIVO,
                "    distinta = not iguales or _hechos(linea) != _hechos(libre)\n",
                "    distinta = not iguales\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 sin los cambios de minuto de orden_directo",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    limites = {minute + k * MINUTE + n for k in range(last + 1) for n"
                " in (delta, -delta)}\n",
                "    limites: set[datetime] = set()\n",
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
                '        firma += ["ejecuta", _como_suceso(ctx, op.tau)]\n',
                '        firma += ["ejecuta"]\n',
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 los cortes de la liberación sin la decisión ni el intento",
        "S28",
        (
            Edit(ALTERNATIVAS, "for s in (ZERO_TIME, q, q + lam)}\n", "for s in (ZERO_TIME,)}\n"),
            Edit(ALTERNATIVAS, "    rec |= {e - q - lam for e in limites | libro}\n", ""),
        ),
    ),
    Mutant(
        "F5E2A-17 la versión liberada al recibirla, sin los canales",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    if not mercado.canales:\n        return recibida\n",
                "    if True:\n        return recibida\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-17 sin los cortes de los canales",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    return known | limites | marca_tau, rec | marca_rec\n",
                "    return known | limites, rec\n",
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
                "    if not linea.posicion.cerrada and _actua(linea, supuestos):\n",
                "    if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2A-20 el disparo propio sin actuar",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    if any(isinstance(v.disparo, Disparo) and v.disparo.operacion in"
                " ops for v in sim.vidas):\n"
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
                '    return any(ids & set(a.suceso.split("+")) for v in sim.vidas for'
                " a in v.asentados)\n",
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
                "        return min(found, key=lambda d: (d.instante, d.cruce)) if"
                " found else None\n",
                "        return found[-1] if found else None\n",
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
                "    return (\n"
                "        cruce_objetivo(ops, t_act, posicion.direccion, plan.objetivo),\n"
                "        cruce_objetivo_velas(velas, t_act, posicion.direccion,"
                " plan.objetivo),\n"
                "    )\n",
                "    op = cruce_objetivo(ops, t_act, posicion.direccion, plan.objetivo)\n"
                "    vela = cruce_objetivo_velas(velas, t_act, posicion.direccion,"
                " plan.objetivo)\n"
                "    if op is not None and vela is not None:\n"
                "        return (op, None) if op.t_lib <= vela.t_lib else (None, vela)\n"
                "    return op, vela\n",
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
        (Edit(MOTOR, "d.instante <= primera.t_d", "d.instante < primera.t_d"),),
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
                "        if s.causa not in CAUSAS_SALIDA or s.cantidad < 0:\n",
                "        if s.cantidad < 0:\n",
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
        (Edit(MOTOR, "d.instante <= primera.t_d", "d.instante + q <= primera.t_d"),),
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
        (Edit(ALTERNATIVAS, "    cola |= set(_consumos(plan, mercado, tiempos, hasta))\n", ""),),
    ),
    Mutant(
        "E4a-23 las versiones solo con el stop inicial",
        "S28",
        (
            Edit(
                ALTERNATIVAS,
                "    return _niveles_desde(plan, minute, caso.hasta)\n",
                "    return (plan.stop,) if plan.stop is not None else ()\n",
            ),
        ),
    ),
    Mutant(
        "E4a-24 la ventana del stop que sigue tras el cierre",
        "S32",
        (
            Edit(
                RESULTADO,
                "        stop_end = min(stop_end, next(s.t_d for s in plan.salidas if"
                " s.id == vida.salida))\n",
                "        pass\n",
            ),
        ),
    ),
    Mutant(
        "E4a-25 el consumo en el instante de la entrada que se rechaza",
        "S34",
        (Edit(MOTOR, "        if s.t_d < antes:\n", "        if s.t_d <= antes:\n"),),
    ),
    Mutant(
        "E4a-27 la cola sin el orden de emisión",
        "S31",
        (
            Edit(
                MOTOR,
                "    return item.suceso.instante, item.prioridad, item.emision, item.suceso.id\n",
                "    return item.suceso.instante, item.prioridad, 0, item.suceso.id\n",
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
    # --- F5-E2c (§7.2.12)
    Mutant(
        "F5E2C-m01 la precedencia sin los testigos: solo por su liberación",
        "S35",
        (
            Edit(
                MOTOR, "    return min(releases, default=cruce.t_lib)\n", "    return cruce.t_lib\n"
            ),
        ),
    ),
    Mutant(
        "F5E2C-m02 una holgura fija en lo que sabía una decisión",
        "S35",
        (
            Edit(
                MOTOR,
                "if v.visto is not None and v.visto <= at)\n",
                "if v.visto is not None and v.visto + ctx.tiempos.L <= at)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m03 lo liberado en el instante de la decisión, fuera",
        "S35",
        (
            Edit(
                MOTOR,
                "if v.visto is not None and v.visto <= at)\n",
                "if v.visto is not None and v.visto < at)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m04 la cancelación sin lo que sabía su decisión",
        "S35",
        (
            Edit(
                MOTOR,
                "Suceso(sid, t_d + lam, antes=_observados(ctx, t_d))",
                "Suceso(sid, t_d + lam)",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m05 la suma de las mejoras de las componentes",
        "S36",
        (
            Edit(
                MOTOR,
                "            run.mejor = max(run.mejor, *(p.res + gap for _, p, gap in hojas))\n",
                "            run.mejor += max(ZERO, *(p.res + gap - run.peor for _, p,"
                " gap in hojas))\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m06 los marks que un grupo deja atrás, juzgados después",
        "S36",
        (Edit(MOTOR, "        _dejar_atras(st, ctx, group)\n", ""),),
    ),
    Mutant(
        "F5E2C-m07 de cada minuto, solo el mark más adverso",
        "S36",
        (
            Edit(
                MOTOR,
                "        out += _extremos(group, d)\n",
                "        out.append(min(group, key=lambda m: m.valor * d))\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m08 el alcance de los marks sin los pagos por venir",
        "S36",
        (
            Edit(
                MOTOR,
                "        if not reach.puede(m.valor):\n",
                "        if not reach.seguro(m.valor):\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m09 una componente acotada con una rama sin resultado",
        "S36",
        (
            Edit(
                MOTOR,
                "        acotado = acotado and len(hojas) == len(otras) and len(estados) == 1\n",
                "        acotado = acotado and len(estados) == 1\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m10 la salida precautoria que solo toma una rama, sin su línea",
        "S43",
        (Edit(MOTOR, "for v in (linea.vida(), *linea.otras))\n", "for v in (linea.vida(),))\n"),),
    ),
    Mutant(
        "F5E2C-m11 la línea asentada, siempre la primera",
        "S43",
        (
            Edit(
                MOTOR,
                "    linea = next(r for r in lineas if r.peor == peor)\n",
                "    linea = lineas[0]\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m12 la suma de las mejoras de los mundos",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        return max(best for best, _ in ends), min(worst for _, worst in ends)\n",
                "        low = min(worst for _, worst in ends)\n"
                "        return low + sum((best - low for best, _ in ends), Decimal(0)), low\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m13 un solo precio para los dos extremos",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        for value in dict.fromkeys(pair):\n            quitar",
                "        for value in (max(pair) if maximo else min(pair),):\n            quitar",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m14 dos versiones que atraviesan el nivel, iguales",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        if pair is None:\n"
                "            return []  # the operation that a version supposes in it\n",
                "        if pair is None or all(alcanzados(v) for v in pair):\n"
                "            return []\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m15 solo los dos extremos, sin los precios intermedios",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "            elif precios:\n"
                "                sin = _con_version(caso, mundo, sola)\n",
                "            elif False:\n                sin = _con_version(caso, mundo, sola)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m16 el extremo menos lejano de las dos versiones",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "max(pair) if maximo else min(pair)\n    precios",
                "min(pair) if maximo else max(pair)\n    precios",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m17 absorbida con algo sin confirmar en medio",
        "S44",
        (Edit(ALTERNATIVAS, "    if mundo.versiones[-1] is not primera:\n", "    if False:\n"),),
    ),
    Mutant(
        "F5E2C-m18 absorbida aunque la salida deje algo abierto",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                '    if primera.motivo == "stop" and otra.motivo != "stop" and'
                " mundo.linea.parcial:\n",
                "    if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m19 activa aunque la suposición no sea la que actúa",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "                own = version.cruza and _interviene(otro.linea, version)\n",
                "                own = version.cruza\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m20 sin las miradas del stop",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "    for k, mirada in enumerate(linea.miradas):\n"
                "        if not vigilado or mirada.instante > max(vigilado):\n",
                "    for k, mirada in enumerate(linea.miradas):\n        if True:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m21 la última recibida, sin confirmar",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "    return bajos is not None and altos is not None and max(bajos) <="
                " precio <= min(altos)\n",
                "    return True\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m22 la última de una mirada que dispara, sin buscar otra detrás",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        if mirada.dispara and first < len(caso.dudas) and"
                " caso.dudas[first] <= mirada.instante:\n",
                "        if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m23 sin la conexión callada",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        if later - pruebas[i - 1] > tiempos.V:\n",
                "        if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m24 la conexión callada con V justos",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "        if later - pruebas[i - 1] > tiempos.V:\n",
                "        if later - pruebas[i - 1] >= tiempos.V:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m25 lo no confirmado, que tampoco es testigo",
        "S35",
        (
            Edit(
                MOTOR,
                "        known += [o for o in mercado.sin_confirmar if _orden_op(o) >= own]\n",
                "",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m26 más mundos que el límite",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "                if len(hechos) > _MAX_MUNDOS:\n",
                "                if False:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m27 F3 sin los libros de las ramas y líneas que no se siguen",
        "S45",
        (
            Edit(
                RESULTADO,
                "    return frozenset((*sim.libros, *sim.soporte, *worlds, *asentados))\n",
                "    return frozenset((*sim.libros, *worlds, *asentados))\n",
            ),
            Edit(
                RESULTADO,
                "    books = sorted({*sim.libros, *sim.soporte, *libros})\n",
                "    books = sorted({*sim.libros, *libros})\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m28 F3 sin los libros de los otros mundos",
        "S45",
        (Edit(RESULTADO, "*sim.soporte, *worlds, *asentados))\n", "*sim.soporte, *asentados))\n"),),
    ),
    Mutant(
        "F5E2C-m29 F3 sin los libros de lo asentado",
        "S45",
        (Edit(RESULTADO, "*sim.soporte, *worlds, *asentados))\n", "*sim.soporte, *worlds))\n"),),
    ),
    Mutant(
        "F5E2C-m30 F3 sin los libros de una corrección anterior",
        "S45",
        (
            Edit(
                VIVO,
                "        moved = corregidos | frozenset(libre.libros)\n",
                "        moved = corregidos\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m31 la recuperación sin los libros de las correcciones",
        "S45",
        (Edit(VIVO, "base, distinta, bloqueada, corregidos\n", "base, distinta, bloqueada\n"),),
    ),
    Mutant(
        "F5E2C-m32 el apoyo sin los libros de una componente",
        "S45",
        (Edit(MOTOR, "        run.soporte |= _tomados(ramas)\n", ""),),
    ),
    Mutant(
        "F5E2C-m33 el apoyo sin los libros de una rama que continúa sola",
        "S45",
        (Edit(MOTOR, "                run.soporte |= child.run.soporte\n", ""),),
    ),
    Mutant(
        "F5E2C-m34 solo las ventanas de la línea seguida",
        "S45",
        (
            Edit(
                RESULTADO,
                "    for vida in sim.vidas:\n        for ventana",
                "    for vida in sim.vidas[:1]:\n        for ventana",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m35 las ventanas de los otros mundos, fuera",
        "S44",
        (
            Edit(
                RESULTADO,
                "    others = (v for w in mundos.todos for v in w.tabla) if mundos is"
                " not None else ()\n",
                "    others = ()\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m36 las ventanas acaban en el instante del cierre",
        "S45",
        (
            Edit(
                MOTOR,
                "                return min(compite_hasta(a.t_eco, delta), hasta)\n",
                "                return min(a.t_eco, hasta)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m37 la del objetivo acaba en el instante de la cancelación",
        "S45",
        (
            Edit(
                RESULTADO,
                "                ends.append(min(compite_hasta(t_eco, tiempos.delta), hasta))\n",
                "                ends.append(min(t_eco, hasta))\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m38 lo que compite, un microsegundo de más",
        "S35",
        (Edit(ORDEN, " + delta - timedelta(microseconds=1)\n", " + delta\n"),),
    ),
    Mutant(
        "F5E2C-m39 las ramas de una componente, gratis",
        "S46",
        (
            Edit(
                RAMAS,
                "        trabajo.gastar(len(orderings) * len(componente))\n",
                "        pass\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m40 lo que simula una línea, gratis",
        "S46",
        (Edit(MOTOR, "    _pagar(ctx, len(sucesos))\n", ""),),
    ),
    Mutant(
        "F5E2C-m41 agotado, con los mundos ya jugados",
        "S46",
        (
            Edit(
                ALTERNATIVAS,
                "    except SinTrabajo as error:\n"
                "        return Mundos((raiz,), False, frozenset(dudosos), str(error))\n",
                "    except SinTrabajo:\n"
                "        return Mundos(tuple(hechos), True, frozenset(dudosos))\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m42 agotado, sin que F2 falle",
        "S46",
        (
            Edit(
                RESULTADO,
                "    if mundos is not None and not mundos.acotados:\n"
                "        return Criterio.FALLA\n",
                "",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m43 agotado en vivo, la diferencia olvidada",
        "S46",
        (
            Edit(
                VIVO, "    if agotada:\n        distinta = vivo is not None and vivo.distinta\n", ""
            ),
        ),
    ),
    Mutant(
        "F5E2C-m44 agotado en vivo, con revisión",
        "S46",
        (
            Edit(
                VIVO, "    if agotada:\n        return Paso(", "    if False:\n        return Paso("
            ),
        ),
    ),
    Mutant(
        "F5E2C-m45 un límite para cada mundo",
        "S46",
        (
            Edit(
                ALTERNATIVAS,
                "                trabajo=self.trabajo,\n",
                "                trabajo=Trabajo(self.trabajo.limite),\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m49 lo que va antes del intento, puesto después de él",
        "S38",
        (
            Edit(
                MOTOR,
                "        if h[:4] >= _clave(last):\n",
                "        if h[:4] < h[:4] or True:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m50 el reintento no vuelve a abrir la componente",
        "S37",
        (
            Edit(
                MOTOR,
                "        if nxt is None:\n            break\n        mayor = ",
                "        if nxt is None or len(group) > 1:\n            break\n        mayor = ",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m51 el número, sin los intentos de la componente",
        "S37",
        (Edit(MOTOR, "        st.attempts = last.intento or 0\n", "        st.attempts += 0\n"),),
    ),
    Mutant(
        "F5E2C-m52 el reintento, fuera si algo va antes que él",
        "S37",
        (
            Edit(
                MOTOR,
                "            first, nuevos = min(mayor, key=_clave), []\n",
                "            break\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m53 la firma, con lo que un hueco deja fuera",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "    ops = (*ctx.operaciones, op) if op is not None and op.t_lib <= hasta "
                "else ctx.operaciones\n",
                "    ops = tuple(\n"
                "        o for o in (*m.operaciones, *((op,) if op else ())) if o.t_lib <= hasta\n"
                "    )\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m46 otro estado residual u otra espera, lo mismo",
        "S38",
        (
            Edit(
                VIVO,
                "    distinta = not iguales or _hechos(linea) != _hechos(libre)\n",
                "    distinta = _hechos(linea) != _hechos(libre)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m47 una línea mejor, confirmada",
        "S39",
        (
            Edit(
                VIVO,
                '            desenlace = "conservada" if gap > 0 else "confirmada"\n',
                '            desenlace = "confirmada"\n',
            ),
        ),
    ),
    Mutant(
        "F5E2C-m48 sin cota, una revisión en cada paso",
        "S39",
        (
            Edit(
                VIVO,
                "    elif bloqueada and distinta and not (vivo and vivo.bloqueada and"
                " vivo.distinta):\n",
                "    elif bloqueada and distinta:\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m54 lo asentado, repetido gratis (F5E2C-09)",
        "S46",
        (
            Edit(
                MOTOR,
                "        rama = _jugar(ctx, before, [group[name].suceso for name in names])\n",
                "        rama = simular_rama(before, [group[name].suceso for name in names])\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m55 las memorias, gratis (F5E2C-09)",
        "S46",
        (
            Edit(
                MOTOR,
                '    """Apply a memory, paid before."""\n    _pagar(ctx, 1)\n',
                '    """Apply a memory, paid before."""\n',
            ),
        ),
    ),
    Mutant(
        "F5E2C-m56 lo que se toma y se deja, gratis",
        "S46",
        (
            Edit(
                MOTOR,
                "            _pagar(ctx, 1)\n"
                "            heapq.heappop(st.heap)  # it does nothing in any order\n",
                "            heapq.heappop(st.heap)  # it does nothing in any order\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m57 el trabajo, pagado después de hacerlo (F5E2C-09)",
        "S46",
        (
            Edit(
                MOTOR,
                "    _pagar(ctx, len(sucesos))\n    return simular_rama(posicion, sucesos)\n",
                "    rama = simular_rama(posicion, sucesos)\n"
                "    _pagar(ctx, len(sucesos))\n"
                "    return rama\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m58 el representante, con el contexto de fuera (F5E2C-08)",
        "S47",
        (
            Edit(
                ALTERNATIVAS,
                "    with accounting():  # exact, never the caller's context: it has to cross",
                "    if True:  # exact, never the caller's context: it has to cross",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m63 el signo del paso del objetivo, con el contexto de fuera (F5E2C-08)",
        "S47",
        (
            Edit(
                ALTERNATIVAS,
                "    with accounting():  # exact, never the caller's context: it has to cross "
                "(F5E2C-08)\n"
                "        paso = _PASO if direccion == 1 else -_PASO  # its sign too: a minus also "
                "rounds\n",
                "    paso = _PASO if direccion == 1 else -_PASO\n    with accounting():\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m59 el alcance, con el contexto de quien llama (F5E2C-08)",
        "S47",
        (
            Edit(
                POSICION,
                "        return ctx.divide(Decimal(limite.numerator), "
                "Decimal(limite.denominator))\n",
                "        return Decimal(limite.numerator) / Decimal(limite.denominator)\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m60 la recuperación que olvida la diferencia (F5E2C-10)",
        "S40",
        (
            Edit(
                VIVO,
                "base, distinta, bloqueada, corregidos\n",
                "base, False, bloqueada, corregidos\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m61 la recuperación que olvida el bloqueo (F5E2C-10)",
        "S40",
        (
            Edit(
                VIVO,
                "base, distinta, bloqueada, corregidos\n",
                "base, distinta, False, corregidos\n",
            ),
        ),
    ),
    Mutant(
        "F5E2C-m62 la recuperación que no repite lo asentado",
        "S40",
        (
            Edit(
                VIVO,
                "    _asentada(caso, _sin_los_llegados(mercado, hasta, fijado), hasta, fijado)\n"
                "    return Vivo(",
                "    return Vivo(",
            ),
        ),
    ),
    # F5-E5b (02 §7.5.18): a second gap in the minute in which the first one ended.
    Mutant(
        "F5E5B-m1 el progreso que retrocede con otro hueco",
        "S17",
        (
            Edit(
                MARCA,
                "            suelo = reached if suelo is None else max(suelo, reached)\n",
                "            suelo = reached\n",
            ),
        ),
    ),
    # A minute whose received operations are not checked, or have two versions (F5E5B-05).
    Mutant(
        "F5E5B-m2 un minuto que espera su comprobación, completo",
        "S15",
        (Edit(VENTANAS, '    "pendiente": Minuto.ESPERA,\n', '    "pendiente": Minuto.CUMPLE,\n'),),
    ),
    Mutant(
        "F5E5B-m3 un minuto que se quedó sin comprobar, completo",
        "S15",
        (Edit(VENTANAS, '    "ausente": Minuto.FALLA,\n', '    "ausente": Minuto.CUMPLE,\n'),),
    ),
    Mutant(
        "F5E5B-m4 dos versiones de una operación, completo",
        "S15",
        (
            Edit(
                VENTANAS,
                '    "contradictoria": Minuto.ALTERNATIVA,',
                '    "contradictoria": Minuto.CUMPLE,',
            ),
        ),
    ),
    Mutant(
        "F5E5B-m5 un discrepante sin comprobar que ya falla",
        "S15",
        (
            Edit(
                VENTANAS,
                'if minuto.estado == "discrepante" and minuto.contraste != "pendiente":',
                'if minuto.estado == "discrepante":',
            ),
        ),
    ),
    Mutant(
        "F5E5B-m6 dos versiones de una operación, con cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                '    if precios and caso.series.last[minute].contraste == "contradictoria":',
                "    if precios and minute is None:",
            ),
        ),
    ),
    # F5-E5b, part 4 (02 §7.5.19): the releases looked up.
    Mutant(
        "F5E5B-m7 la liberación directa, sin mirar los huecos",
        "S18",
        (
            Edit(
                MARCA,
                "                if all(\n                    known > first",
                "                if True or all(\n                    known > first",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m8 un hueco resuelto que acaba después del dato",
        "S18",
        (Edit(MARCA, " and closed <= first and end < tau)\n", " and closed <= first)\n"),),
    ),
    Mutant(
        "F5E5B-m9 la liberación sin esperar a la prueba de vida",
        "S18",
        (
            Edit(
                MARCA,
                "                first = max(alone, proofs[n])\n",
                "                first = alone\n",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m10 el valor que no avanza un canal periódico",
        "S18",
        (Edit(MARCA, "            if not taus or tau > taus[-1]:\n", "            if True:\n"),),
    ),
    Mutant(
        "F5E5B-m11 la otra versión de una operación, fuera de la cota",
        "S44",
        (Edit(ALTERNATIVAS, "    for v in caso.variantes:\n", "    for v in ():\n"),),
    ),
    Mutant(
        "F5E5B-m12 solo cuenta la primera versión de una operación",
        "S44",
        (
            Edit(
                ALTERNATIVAS, "    for v in caso.variantes:\n", "    for v in caso.variantes[:1]:\n"
            ),
        ),
    ),
    Mutant(
        "F5E5B-m13 una versión que no alcanza nada, sin cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "            if _alcanzados(motivo, direccion, _niveles_de(caso, motivo, minute),"
                " v.precio):\n",
                "            if _niveles_de(caso, motivo, minute):\n",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m14 una versión de después del cierre, sin cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "not _floor(ventana.desde) <= minute <= ventana.hasta:",
                "not _floor(ventana.desde) <= minute:",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m15 la última de una mirada, con otra versión y con cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "if v.tau <= mirada.instante and (last is None or last.tau <= v.tau):",
                "if v.tau is None:",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m16 una versión anterior a la última de una mirada, sin cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "if v.tau <= mirada.instante and (last is None or last.tau <= v.tau):",
                "if v.tau <= mirada.instante:",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m17 la otra versión de una operación, antes de recibirla",
        "S44",
        (
            Edit(
                MOTOR,
                "for v in self.variantes if v.disponible_en <= hasta",
                "for v in self.variantes",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m18 una copia de una operación, como otra versión",
        "S44",
        (
            Edit(
                MOTOR,
                "            said[v.tau, v.precio] = v\n",
                "            said[v.tau, v.precio] = v\n"
                "        else:\n"
                "            said[v.tau, v.precio + len(said)] = v\n",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m19 la otra versión de una operación de un hueco, sin cota",
        "S44",
        (
            Edit(
                ALTERNATIVAS,
                "if de_vela is not None and _floor(v.tau) not in de_vela\n",
                "if v is not None\n",
            ),
        ),
    ),
    Mutant(
        "F5E5B-m20 la otra versión de una operación, solo en lo observado",
        "S44",
        (Edit(ALTERNATIVAS, "                _sin_variantes(caso, otro)\n", ""),),
    ),
    Mutant(
        "F5E5B-m21 un testigo con dos versiones, por cierto",
        "S44",
        (Edit(ALTERNATIVAS, "        _sin_testigo(caso, mundo)\n", "        pass\n"),),
    ),
    Mutant(
        "F5E5B-m22 un testigo que solo dice de más",
        "S44",
        (Edit(ALTERNATIVAS, "for ops in (minimo, todas)", "for ops in (minimo,)"),),
    ),
    Mutant(
        "F5E5B-m23 un testigo que solo dice de menos",
        "S44",
        (Edit(ALTERNATIVAS, "for ops in (minimo, todas)", "for ops in (todas,)"),),
    ),
    Mutant(
        "F5E5B-m24 un testigo desde la primera de sus versiones",
        "S44",
        (Edit(ALTERNATIVAS, "t_lib=max(o.t_lib for o in ops)", "t_lib=min(o.t_lib for o in ops)"),),
    ),
    Mutant(
        "F5E5B-m25 un testigo de un cruce que no compite, sin cota",
        "S44",
        (Edit(ALTERNATIVAS, "                and _floor(v.desde) <= minute <= v.hasta\n", ""),),
    ),
    Mutant(
        "F5E5B-m26 una versión, desde la última vez que se recibe",
        "S44",
        (
            Edit(
                MOTOR,
                "v.disponible_en < before.disponible_en",
                "v.disponible_en > before.disponible_en",
            ),
        ),
    ),
    Mutant(
        "F5E6A-m01 la espera de los mundos no se dobla",
        "S46",
        (Edit(TRABAJO, "min(ESPERA * 2**pasos, TOPE)", "min(ESPERA, TOPE)"),),
    ),
    Mutant(
        "F5E6A-m02 la espera de los mundos, sin tope",
        "S46",
        (Edit(TRABAJO, "min(ESPERA * 2**pasos, TOPE)", "ESPERA * 2**pasos"),),
    ),
    Mutant(
        "F5E6A-m03 los mundos se intentan un lote más tarde",
        "S46",
        (Edit(TRABAJO, "return hasta < self.hasta", "return hasta <= self.hasta"),),
    ),
    Mutant(
        "F5E6A-m04 con los mundos aplazados, la cuenta libre",
        "S46",
        (Edit(VIVO, 'agotada = alcance != "completos"', 'agotada = alcance == "agotados"'),),
    ),
    Mutant(
        "F5E6A-m05 los mundos aplazados se calculan igual",
        "S46",
        (Edit(VIVO, "    if not aplazar:\n", "    if True:\n"),),
    ),
    Mutant(
        "F5E6A-m06 un paso que aplaza no asienta",
        "S46",
        (
            Edit(
                VIVO,
                "        return Paso(estado, linea, libre, nuevos, None, found, alcance)\n",
                "        booked = () if aplazar else nuevos\n"
                "        return Paso(estado, linea, libre, booked, None, found, alcance)\n",
            ),
        ),
    ),
)

RULES_S = re.compile(r"^(K?S\d+(?:, K?S\d+)*) \| (.*)")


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
