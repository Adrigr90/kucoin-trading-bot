"""Mutation testing of the rules of the minutes without trades of the calibration (02 §6.11.13):
it puts back, one at a time, the bugs that the design avoids, and checks that a test catches
each one by what it compares.

A mutant names the test that is written for its rule. A cause counts only if it is a comparison
of a test (``AssertionError``) or a refusal that did not happen (pytest's ``DID NOT RAISE``); any
other exception, a test omitted or a run that did not end measure nothing, as in
``tools/mutantes_riesgo.py`` (F4E3-22), whose classification this one uses with the name of each
test as its rule. The outcomes: ``CAZADO``, by its own test; ``OTRA_REGLA``, only by others;
``ESCAPA``, by none; ``ERROR``, nothing was measured.

It ends with 2 if something was not measured, with 1 if some mutant is not caught by its own
test, and with 0 otherwise. Usage, from the repository root (it restores every file it touches;
never while another test runs on the same checkout)::

    python -m tools.mutantes_calibracion [--only TEXT ...] [--parte i/n] [--sql]

``--sql`` measures the ones of the query of the candles, which need the base of the tests.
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

import pytest

from tools import mutantes_riesgo as base
from tools.mutantes_riesgo import Edit, Failure, Measure, Mutant

REPO = Path(__file__).resolve().parents[1]
CALIBRACION = REPO / "tools" / "calibracion"
MEDIDAS = CALIBRACION / "medidas.py"
NUCLEO = CALIBRACION / "nucleo.py"
GRABADOR = CALIBRACION / "grabador.py"
DESARROLLO = CALIBRACION / "desarrollo.py"
CINTA = CALIBRACION / "cinta.py"
DESCARGA = CALIBRACION / "descargar_cinta.py"
CALIBRADOR = REPO / "tools" / "calibrar_riesgo.py"
TWICE = "test_an_instrument_twice_in_the_universe_writes_nothing"
DE_KRAKEN = REPO / "tools" / "calibrar_kraken.py"
VELAS = CALIBRACION / "sql" / "por_dia" / "velas_last.sql"

#: The tests of each file: every one of them, for each mutant of it.
TESTS = {
    MEDIDAS: ["puntos", "medidas", "nucleo"],
    NUCLEO: ["nucleo"],
    GRABADOR: ["grabador"],
    DESARROLLO: ["desarrollo"],
    CINTA: ["cinta"],
    DESCARGA: ["descarga"],
}


def _one(path: Path, label: str, test: str, old: str, new: str) -> Mutant:
    return Mutant(label, test, (Edit(path, old, new),))


PROPAGACION = (
    _one(
        MEDIDAS,
        "P01 el ancla sobrevive a un minuto que no da nada",
        "test_a_gap_cuts_the_anchor",
        "        cierres = () if punto is None else punto.cierres\n",
        "        cierres = cierres if punto is None else punto.cierres\n",
    ),
    _one(
        MEDIDAS,
        "P02 un minuto sin operaciones arrastra un solo cierre",
        "test_the_two_closes_of_a_disagreement_live_on_while_nothing_is_traded",
        "Punto(max(cierres), min(cierres), cierres, dato.regla)",
        "Punto(cierres[0], cierres[0], cierres[:1], dato.regla)",
    ),
    _one(
        MEDIDAS,
        "P03 el máximo de una discrepante es el de la oficial",
        "test_a_disagreement_gives_the_envelope_of_every_candle",
        "max(v.high for v in dato.velas)",
        "dato.velas[0].high",
    ),
    _one(
        MEDIDAS,
        "P04 el mínimo de una discrepante es el de la oficial",
        "test_a_disagreement_gives_the_envelope_of_every_candle",
        "min(v.low for v in dato.velas)",
        "dato.velas[0].low",
    ),
    _one(
        MEDIDAS,
        "P05 una discrepante deja solo el cierre oficial",
        "test_a_disagreement_gives_the_envelope_of_every_candle",
        "tuple(sorted({v.close for v in dato.velas}))",
        "(dato.velas[0].close,)",
    ),
    _one(
        MEDIDAS,
        "P06 el rango mira un solo cierre del minuto anterior",
        "test_no_sample_is_less_than_the_range_of_a_path",
        "        for close in closes[start - 1]:\n",
        "        for close in closes[start - 1][:1]:\n",
    ),
    _one(
        MEDIDAS,
        "P07 el rango mira solo el último cierre del minuto anterior",
        "test_no_sample_is_less_than_the_range_of_a_path",
        "        for close in closes[start - 1]:\n",
        "        for close in closes[start - 1][-1:]:\n",
    ),
    _one(
        MEDIDAS,
        "P08 el rango es el de todos los cierres a la vez",
        "test_the_samples_are_those_of_the_table",
        "max(high[highs[0]], close), min(low[lows[0]], close)",
        "max(high[highs[0]], *closes[start - 1]), min(low[lows[0]], *closes[start - 1])",
    ),
    _one(
        MEDIDAS,
        "P09 una ventana no necesita el minuto anterior",
        "test_the_samples_are_those_of_the_table",
        "        if start < 1 or run < k + 1:\n",
        "        if start < 1 or run < k:\n",
    ),
    _one(
        MEDIDAS,
        "P10 un minuto no elegible da muestra",
        "test_the_samples_are_those_of_the_table",
        "        run = run + 1 if minute is not None and not excluded[i] else 0\n",
        "        run = run + 1 if minute is not None else 0\n",
    ),
    _one(
        MEDIDAS,
        "P11 una regla en el minuto anterior no se cuenta",
        "test_the_windows_of_each_rule_are_told_apart",
        "if last[regla] >= start - 1]",
        "if last[regla] >= start]",
    ),
    _one(
        MEDIDAS,
        "P12 las muestras sin reglas son todas",
        "test_the_windows_of_each_rule_are_told_apart",
        "        if not ruled:\n",
        "        if True:\n",
    ),
    _one(
        NUCLEO,
        "P13 la cobertura solo cuenta las velas",
        "test_the_minutes_without_trades_are_not_gaps",
        "for p, x in zip(self.puntos, self.excluded, strict=True)",
        "for p, x in zip(self.velas, self.excluded, strict=True)",
    ),
    _one(
        NUCLEO,
        "P14 b_d y el ATR toman los minutos de las reglas",
        "test_a_disagreement_is_a_sample_of_g_and_not_of_the_rest",
        "        return [d if isinstance(d, Vela) else None for d in self.datos]\n",
        "        return [p and Vela(p.high, p.low, p.cierres[0]) for p in self.puntos]\n",
    ),
    _one(
        NUCLEO,
        "P15 el valor sin reglas es el de todas las muestras",
        "test_each_row_of_g_says_how_much_rests_on_the_rules",
        "quantile(found.limpias, P99)",
        "quantile(found.muestras, P99)",
    ),
)

MINUTE = "test_what_each_minute_of_the_recorder_is"
CHANNEL = "test_the_channel_of_an_instrument_is_that_of_the_whole_window"
WRONG_CHANNEL = "test_a_channel_with_what_cannot_be"
RECORDER = (
    _one(
        GRABADOR,
        "A01 cualquier minuto sin vela está sin operaciones",
        MINUTE,
        '        return Silencio("A") if state == SILENT else None\n',
        '        return Silencio("A")\n',
    ),
    _one(
        GRABADOR,
        "A02 un minuto sin operaciones probable no da nada",
        MINUTE,
        '        return Silencio("A") if state == SILENT else None\n',
        "        return None\n",
    ),
    _one(
        GRABADOR,
        "A03 un minuto sin vela en un estado desconocido",
        "test_a_minute_without_a_candle_says_why",
        "        if state != SILENT and state not in UNKNOWN:\n",
        "        if False:\n",
    ),
    _one(
        GRABADOR,
        "A04 un minuto que llega dos veces",
        "test_a_minute_comes_once",
        "        if seen[key][i]:\n",
        "        if False:\n",
    ),
    _one(
        GRABADOR,
        "A05 un minuto anterior a la apertura da lo que dice su fila",
        "test_before_an_opening_there_is_nothing",
        "        if not serie.excluded[i]:\n            serie.datos[i] = dato\n",
        "        if True:\n            serie.datos[i] = dato\n",
    ),
    _one(
        GRABADOR,
        "A06 un minuto sin vela contradice la apertura",
        "test_before_an_opening_there_is_nothing",
        '        elif row["high"]:\n',
        "        else:\n",
    ),
    _one(
        GRABADOR,
        "C01 una discrepante sola vale por la oficial",
        MINUTE,
        "for other in others))) if others else None\n",
        "for other in others))) if others else candle\n",
    ),
    _one(
        GRABADOR,
        "C02 de una discrepante se mira una sola vela del WebSocket",
        MINUTE,
        "for other in others))) if others else None\n",
        "for other in others[:1]))) if others else None\n",
    ),
    _one(
        GRABADOR,
        "C03 las velas del WebSocket de otro estado",
        MINUTE,
        'if state == "discrepante" and row["otras"] else []',
        'if row["otras"] else []',
    ),
    _one(
        GRABADOR,
        "D01 el 80 % exacto no basta",
        CHANNEL,
        "sum(depths[50].values()) >= _enough(rejilla.intervalos)",
        "sum(depths[50].values()) > _enough(rejilla.intervalos)",
    ),
    _one(
        GRABADOR,
        "D02 el canal exige el 80 % de cada día",
        CHANNEL,
        "        depth = 50 if whole else 5\n",
        "        depth = 5 if Canal(50, depths[50]).dias_bajos else 50\n",
    ),
    _one(
        GRABADOR,
        "D03 un día en el 80 % exacto es bajo",
        CHANNEL,
        "self.por_dia.get(day, 0) < _enough(slots)",
        "self.por_dia.get(day, 0) <= _enough(slots)",
    ),
    Mutant(
        "D04 un día que no es de la ventana",
        WRONG_CHANNEL,
        (
            Edit(GRABADOR, "        if day not in slots_of:\n", "        if False:\n"),
            Edit(GRABADOR, "not 0 <= slots <= slots_of[day]", "slots > slots_of.get(day, slots)"),
        ),
    ),
    _one(
        GRABADOR,
        "D05 más intervalos de los que tiene el día",
        WRONG_CHANNEL,
        " or not 0 <= slots <= slots_of[day]:\n",
        ":\n",
    ),
    _one(
        GRABADOR,
        "D06 un día dos veces",
        WRONG_CHANNEL,
        'if day in depths[int(row["depth"])] or not 0',
        "if not 0",
    ),
    _one(
        GRABADOR,
        "D07 los libros de los dos canales",
        "test_books_read_with_the_multiplier_of_their_instant",
        'if key not in chosen or chosen[key].depth != int(row["depth"]):',
        "if key not in chosen:",
    ),
)

DAYS = "test_a_day_that_does_not_agree_accredits_nothing_of_it"
JUMP = "test_a_jump_that_does_not_come_back_is_not_taken_for_silence"
REACH = "test_the_reach_of_an_interruption"
RULED_OUT = "test_what_the_reference_cannot_rule_out_is_an_interruption"
STATES = "test_the_other_states_are_of_the_run_and_are_not_accredited"
SILENT = "silent[i] = not (some or cause is not None or long_run[i] or near[i])"
TAPE = (
    _one(
        CINTA,
        "B01 un ausente con operaciones en la cinta se acredita",
        JUMP,
        SILENT,
        "silent[i] = not (cause is not None or long_run[i] or near[i])",
    ),
    _one(
        CINTA,
        "B02 un día que no vale acredita los suyos",
        DAYS,
        SILENT,
        "silent[i] = not (some or long_run[i] or near[i])",
    ),
    _one(
        CINTA,
        "B03 una racha larga se acredita",
        "test_a_run_of_more_than_an_hour_is_doubtful_by_itself",
        SILENT,
        "silent[i] = not (some or cause is not None or near[i])",
    ),
    _one(
        CINTA,
        "B04 una racha cerca de una interrupción se acredita",
        "test_a_run_near_an_interruption_is_left_out_whole",
        SILENT,
        "silent[i] = not (some or cause is not None or long_run[i])",
    ),
    _one(
        CINTA,
        "B05 una vela sin operaciones en la cinta no invalida el día",
        "test_the_validation_is_of_the_history_being_calibrated",
        '        return "vela_sin_operaciones"\n',
        "        return None\n",
    ),
    _one(
        DESARROLLO,
        "B06 una vela de volumen 0 tiene operaciones",
        "test_the_state_and_the_trades_of_each_minute",
        "traded.append(candle is not None and candle.volume > 0)",
        "traded.append(candle is not None)",
    ),
    _one(
        CINTA,
        "B07 un día que no está en el resumen vale",
        DAYS,
        '        return "no_esta_en_el_resumen"\n',
        "        return None\n",
    ),
    _one(
        CINTA,
        "B08 un día sin mapa vale",
        DAYS,
        "    if dia.marcas is None:\n        return dia.causa\n",
        "    if dia.marcas is None:\n        return None\n",
    ),
    _one(
        CINTA,
        "B09 el 1 % exacto de los días ya no se aplica",
        DAYS,
        "bad.total() > LIMITE * days",
        "bad.total() >= LIMITE * days",
    ),
    _one(
        CINTA,
        "B10 más del 1 % de los días no importa",
        DAYS,
        "bad.total() > LIMITE * days",
        "False",
    ),
    _one(
        CINTA,
        "B11 el 1 % exacto de los minutos ya no se aplica",
        "test_the_limit_of_the_absent_minutes_with_trades",
        "traded > LIMITE * total",
        "traded >= LIMITE * total",
    ),
    _one(
        CINTA,
        "B12 más del 1 % de los minutos no importa",
        "test_the_limit_of_the_absent_minutes_with_trades",
        "traded > LIMITE * total",
        "False",
    ),
    _one(
        CINTA,
        "B13 una racha de una hora justa es dudosa",
        "test_a_run_of_more_than_an_hour_is_doubtful_by_itself",
        "if run.minutos > RACHA:",
        "if run.minutos >= RACHA:",
    ),
    _one(
        CINTA,
        "B14 la interrupción llega 59 minutos antes",
        REACH,
        "i.racha.desde - MARGEN,",
        "i.racha.desde - MARGEN + 1,",
    ),
    _one(
        CINTA,
        "B15 la interrupción llega 59 minutos después",
        REACH,
        "i.racha.hasta + MARGEN)",
        "i.racha.hasta + MARGEN - 1)",
    ),
    _one(
        CINTA,
        "B16 solo quedan fuera los minutos que toca la interrupción",
        "test_a_run_across_midnight_is_one",
        "            near[span] = [True] * run.minutos\n",
        "            for i in range(run.desde, run.hasta + 1):\n"
        "                near[i] = any(first <= i <= end for first, end in zones)\n",
    ),
    _one(
        CINTA,
        "B17 las rachas se parten a medianoche",
        "test_a_run_across_midnight_is_one",
        "    for run in rachas(without):\n",
        "    for run in (\n"
        "        Racha(r.desde + n, r.hasta + n)\n"
        "        for n in range(0, size, DIA)\n"
        "        for r in rachas(without[n : n + DIA])\n"
        "    ):\n",
    ),
    _one(
        CINTA,
        "B18 los minutos de antes de la apertura son de la racha",
        "test_the_minutes_before_the_opening_are_of_no_run",
        "        candle is None and not out\n",
        "        candle is None\n",
    ),
    _one(
        CINTA,
        "B19 las rachas son solo de minutos ausentes",
        STATES,
        "    for run in rachas(without):\n",
        "    for run in rachas(absent):\n",
    ),
    _one(
        CINTA,
        "B20 un minuto no descargado se acredita",
        STATES,
        "        gone and state is Presence.AUSENTE\n",
        "        gone\n",
    ),
    _one(
        CINTA,
        "B21 la cinta de otro contrato",
        "test_the_validation_is_of_the_history_being_calibrated",
        "cinta.dias.get(contrato, {})",
        "next(iter(cinta.dias.values()), {})",
    ),
    _one(
        CINTA,
        "B22 la cinta de otro día",
        "test_an_absent_minute_without_trades_in_the_tape_had_none",
        "first_day + n * DAY",
        "first_day + (n + 1) * DAY",
    ),
    _one(
        CINTA,
        "I01 cinco minutos de la referencia son una interrupción",
        RULED_OUT,
        "run.minutos > INTERRUPCION",
        "run.minutos >= INTERRUPCION",
    ),
    _one(
        CINTA,
        "I02 un minuto de la referencia sin descargar no importa",
        RULED_OUT,
        "any(state is not Presence.AUSENTE for state in states)",
        "False",
    ),
    _one(
        CINTA,
        "I03 una racha al principio de la ventana no importa",
        RULED_OUT,
        "run.desde == 0 or run.hasta == last",
        "run.hasta == last",
    ),
    _one(
        CINTA,
        "I04 una racha al final de la ventana no importa",
        RULED_OUT,
        "run.desde == 0 or run.hasta == last",
        "run.desde == 0",
    ),
    _one(
        CINTA,
        "I05 una referencia que empieza dentro de la ventana",
        RULED_OUT,
        "    if any(reference.excluded):\n",
        "    if False:\n",
    ),
)

REFUSED = "test_a_summary_that_does_not_say_what_it_should_is_refused"
FILE = "test_the_size_and_the_sums_are_those_of_the_outcome"
SUMMARY = (
    _one(
        CINTA,
        "R01 un resumen de otro formato",
        REFUSED,
        'if not isinstance(data, dict) or data.get("formato") != FORMATO:',
        "if not isinstance(data, dict):",
    ),
    _one(
        CINTA,
        "R02 un resumen con otra clave",
        REFUSED,
        "        if set(data) != _CABECERA:\n",
        "        if set(data) < _CABECERA:\n",
    ),
    _one(
        CINTA,
        "R03 un resumen de otra ventana",
        REFUSED,
        '        if data["ventana"] != {"inicio": window.inicio.isoformat(), "fin": '
        "window.fin.isoformat()}:\n",
        "        if False:\n",
    ),
    _one(
        CINTA,
        "R04 un resumen sin el código que lo hizo",
        REFUSED,
        '        if not _COMMIT.fullmatch(data["commit"]):\n',
        "        if False:\n",
    ),
    _one(
        CINTA,
        "R05 una hora sin zona",
        REFUSED,
        '        if datetime.fromisoformat(data["descarga"]).tzinfo is None:\n',
        "        if False:\n",
    ),
    _one(
        CINTA,
        "R06 contratos repetidos o sin orden",
        REFUSED,
        "if contracts != sorted(set(contracts)) or sorted(days) != contracts:",
        "if sorted(days) != sorted(set(contracts)):",
    ),
    _one(
        CINTA,
        "R07 los días de un contrato que no nombra",
        REFUSED,
        "if contracts != sorted(set(contracts)) or sorted(days) != contracts:",
        "if contracts != sorted(set(contracts)):",
    ),
    _one(
        CINTA,
        "R08 un día que no es de la ventana",
        REFUSED,
        "                if text != dia.isoformat() or not (\n"
        "                    window.inicio <= opening and opening + DAY <= window.fin\n"
        "                ):\n",
        "                if text != dia.isoformat():\n",
    ),
    _one(
        CINTA,
        "R09 la entrada de otro contrato o de otro día",
        REFUSED,
        '    if entry["url"] != direccion(contrato, dia):\n',
        "    if False:\n",
    ),
    _one(
        CINTA,
        "R10 una entrada sin sus campos o con otros",
        REFUSED,
        "    if not isinstance(entry, dict) or set(entry) != _DIA:\n",
        "    if not isinstance(entry, dict) or set(entry) < _DIA:\n",
    ),
    _one(
        CINTA,
        "R11 un mapa cuya suma no es la publicada",
        REFUSED,
        "    return bool(published == own)\n",
        "    return True\n",
    ),
    _one(
        CINTA,
        "R12 un mapa que no dice lo que sus operaciones",
        REFUSED,
        "    if not (sum(found) <= trades and bool(trades) == any(found)):\n",
        "    if False:\n",
    ),
    _one(
        CINTA,
        "R13 una causa desconocida",
        REFUSED,
        "(causa not in CAUSAS or text is not None or",
        "(text is not None or",
    ),
    _one(
        CINTA,
        "R14 una causa con su mapa",
        REFUSED,
        "causa not in CAUSAS or text is not None or",
        "causa not in CAUSAS or",
    ),
    _one(
        CINTA,
        "R15 una causa con sus operaciones",
        REFUSED,
        " or trades is not None):\n",
        "):\n",
    ),
    _one(
        CINTA,
        "R16 el tamaño del archivo no se mira",
        FILE,
        "    if type(size) is not int or size < least or own is None:\n",
        "    if own is None:\n",
    ),
    _one(
        CINTA,
        "R17 un tamaño que es un sí o un no",
        FILE,
        "    if type(size) is not int or size",
        "    if not isinstance(size, int) or size",
    ),
    _one(
        CINTA,
        "R18 un día leído de un archivo vacío",
        FILE,
        '    least = 1 if causa in (None, "de_otro_dia") else 0\n',
        "    least = 0\n",
    ),
    _one(
        CINTA,
        "R19 un archivo vacío que no se pudo leer se rechaza",
        FILE,
        '    least = 1 if causa in (None, "de_otro_dia") else 0\n',
        "    least = 1\n",
    ),
    _one(
        CINTA,
        "R20 un día sin archivo con su tamaño",
        FILE,
        "        return size is None and own is None and published is None\n",
        "        return own is None and published is None\n",
    ),
    _one(
        CINTA,
        "R21 sin suma publicada, con ella",
        FILE,
        "        return published is None\n",
        "        return True\n",
    ),
    _one(
        CINTA,
        "R22 dos sumas distintas que son la misma",
        FILE,
        "        return published is not None and published != own\n",
        "        return published is not None\n",
    ),
)

SAID = "test_what_the_summary_says_of_each_file"
UNREADABLE = "test_a_row_that_does_not_read_leaves_the_day_without_a_map"
DAY = "test_the_minutes_of_the_trades_of_a_day"
DOWNLOAD = (
    _one(
        DESCARGA,
        "V01 la suma no se compara",
        SAID,
        '    if said[0] != entry["md5"]:\n',
        "    if False:\n",
    ),
    _one(
        DESCARGA,
        "V02 que KuCoin no responda es que no hay archivo",
        "test_only_a_404_says_that_there_is_no_file",
        '    raise SinRed(f"{url}: {reason!r}")\n',
        "    return None\n",
    ),
    _one(
        DESCARGA,
        "V03 cualquier error de KuCoin es que no hay archivo",
        "test_only_a_404_says_that_there_is_no_file",
        "            if error.code == 404:\n",
        "            if error.code >= 400:\n",
    ),
    _one(
        DESCARGA,
        "V04 una operación del día anterior",
        DAY,
        "if pc.min(since).as_py() < 0 or pc.max",
        "if pc.max",
    ),
    _one(
        DESCARGA,
        "V05 una operación del día siguiente",
        DAY,
        " or pc.max(since).as_py() >= cinta.DIA * 60_000:",
        ":",
    ),
    _one(
        DESCARGA,
        "V06 un precio o un tamaño de 0",
        UNREADABLE,
        "pc.greater(table[name], 0)",
        "pc.greater_equal(table[name], 0)",
    ),
    _one(
        DESCARGA,
        "V07 un precio infinito",
        UNREADABLE,
        "pc.and_(pc.is_finite(table[name]), pc.greater(table[name], 0))",
        "pc.greater(table[name], 0)",
    ),
    _one(
        DESCARGA,
        "V08 el lado no se mira",
        UNREADABLE,
        "for good in (named, sides, *numbers)):",
        "for good in (named, *numbers)):",
    ),
    _one(
        DESCARGA,
        "V09 el día de la apertura no se pide",
        "test_the_days_with_some_eligible_minute",
        "day + cinta.DAY - MINUTE >= apertura",
        "day >= apertura",
    ),
    _one(
        DESCARGA,
        "V10 lo ya anotado se pide otra vez",
        "test_it_goes_on_where_it_stopped",
        "            if (contrato, dia) not in done\n",
        "",
    ),
    _one(
        DESCARGA,
        "V11 las notas de otro código",
        "test_the_notes_of_another_code_or_of_other_contracts_are_not_used",
        "        if json.loads(first) != head:\n",
        "        if False:\n",
    ),
    _one(
        DESCARGA,
        "V12 un día que no es del desarrollo",
        "test_a_day_outside_the_development_is_refused",
        "        if not (window.inicio <= opening and opening + cinta.DAY <= window.fin):\n",
        "        if False:\n",
    ),
    _one(
        DESCARGA,
        "V13 un resumen se escribe otra vez",
        "test_the_download_is_one_file_that_reads_whole",
        "    if salida.exists():\n",
        "    if False:\n",
    ),
    _one(
        DESCARGA,
        "V14 el lado en mayúsculas no se lee",
        "test_the_side_may_come_in_capitals",
        'pc.is_in(pc.utf8_lower(table["side"]), value_set',
        'pc.is_in(table["side"], value_set',
    ),
    _one(
        DESCARGA,
        "V15 una operación sin su identificador",
        UNREADABLE,
        "for good in (named, sides, *numbers)):",
        "for good in (sides, *numbers)):",
    ),
)

EACH_ONCE = "test_each_minute_comes_once_with_what_the_recorder_knows_of_it"
LATE = """                 UNION ALL
                 SELECT l.high, l.low, l.close, l.published_at FROM market.late_ws_candles AS l
                 WHERE l.market = c.market AND l.symbol = c.symbol AND l.open_time = c.open_time
                   AND l.open_time >= :'dia'::date AND l.open_time < :'dia'::date + 1) AS o
"""
SQL = (
    _one(VELAS, "Q01 sin las velas tardías del WebSocket", EACH_ONCE, LATE, ") AS o\n"),
    _one(
        VELAS,
        "Q02 las velas del WebSocket de cualquier estado",
        EACH_ONCE,
        "CASE WHEN c.state = 'discrepante' THEN (",
        "CASE WHEN true THEN (",
    ),
    _one(
        VELAS,
        "Q03 el estado de un minuto que tiene vela",
        EACH_ONCE,
        "                  WHERE c.series = 'last' AND c.market = m.market",
        "                  WHERE false AND c.series = 'last' AND c.market = m.market",
    ),
    _one(
        VELAS,
        "Q04 los estados de antes de la ventana",
        EACH_ONCE,
        "  AND m.minute_start >= '2026-11-19 22:10:00+00' AND",
        "  AND",
    ),
    _one(
        VELAS,
        "Q05 los estados de después de la ventana",
        EACH_ONCE,
        " AND m.minute_start < '2026-12-20 00:00:00+00'\n",
        "\n",
    ),
    _one(
        VELAS,
        "Q06 los estados de otro instrumento",
        EACH_ONCE,
        "  AND (m.market, m.symbol) IN (SELECT u.market, u.symbol FROM u)\n",
        "",
    ),
    _one(
        VELAS,
        "Q07 las velas de otra serie",
        EACH_ONCE,
        "WHERE c.series = 'last'\n  AND c.open_time",
        "WHERE true\n  AND c.open_time",
    ),
)

#: The one of the whole tool: its tests take a minute.
TOOL = (
    _one(
        CALIBRADOR,
        "T01 la cinta no se usa",
        "test_the_tape_and_the_rules_are_in_the_figures",
        '            if market == "FUTURES":\n                accredited',
        '            if market == "OTRO":\n                accredited',
    ),
)

INSIDE = "test_the_contract_with_everything_is_in_and_the_others_say_why_not"
BOOKS = "test_the_books_are_those_of_50_levels_if_there_are_and_if_not_those_of_5"
FEW = "test_with_less_than_three_instruments_there_is_no_set"
CAPTURE = "test_only_a_whole_capture_of_before_the_cut_gives_the_fee"
OPENING = "test_two_openings_or_one_without_its_zone_stop_it"
#: What Kraken's calibration adds (§7.12.6), wherever it is: its tests are the ones of its tool,
#: and of the core if it is there.
KRAKEN = (
    _one(
        DE_KRAKEN,
        "K01 basta un instrumento",
        FEW,
        "MINIMO: Final = 3",
        "MINIMO: Final = 1",
    ),
    _one(
        DE_KRAKEN,
        "K02 el horizonte se mide sin mirar si la vela heredó su apertura",
        "test_the_engine_is_asked_as_kraken_needs",
        "hereda_apertura=True",
        "hereda_apertura=False",
    ),
    _one(
        GRABADOR,
        "K03 los libros son siempre los de 5",
        BOOKS,
        "        depth = 50 if whole else 5\n",
        "        depth = 5\n",
    ),
    _one(
        NUCLEO,
        "K04 b_d es el menor de sus fuentes",
        "test_the_basis_is_the_greater_of_the_two_sources",
        "(max(known[1]), max(known[-1]))",
        "(min(known[1]), min(known[-1]))",
    ),
    _one(
        NUCLEO,
        "K05 basta con el b_d de una fuente",
        "test_with_two_sources_the_basis_needs_both",
        "all(len(known[d]) == len(sources) for d in sides)",
        "all(known[d] for d in sides)",
    ),
    _one(
        NUCLEO,
        "K06 la cobertura del b_d del desarrollo es sobre los minutos del grabador",
        "test_exactly_the_80_percent_is_enough_and_one_minute_less_is_not",
        "Coverage(len(pairs), coverage_of_minutes(fuente.states()).population)",
        "Coverage(len(pairs), population)",
    ),
    _one(
        GRABADOR,
        "K07 una apertura se mira en la ventana de KuCoin",
        "test_a_contract_that_opens_within_the_given_window_has_nothing_before_it",
        "eligibility(rejilla.ventana.inicio + MINUTE * i, evidence)",
        "eligibility(WINDOW.inicio + MINUTE * i, evidence)",
    ),
    _one(
        GRABADOR,
        "K08 los días de un canal son los de la ventana de KuCoin",
        BOOKS,
        "        slots_of = self.rejilla.por_dia\n",
        "        slots_of = SLOTS_OF\n",
    ),
    _one(
        DE_KRAKEN,
        "K09 la segunda versión tiene 28 días",
        "test_there_is_a_second_version_of_30_days_and_no_third",
        '"k2": 30',
        '"k2": 28',
    ),
    _one(
        DE_KRAKEN,
        "K10 vale una captura del mismo instante del corte",
        CAPTURE,
        'instant(row["received_at"]) >= ventana.fin',
        'instant(row["received_at"]) > ventana.fin',
    ),
    _one(
        DE_KRAKEN,
        "K11 no se mira si la captura es la que se guardó",
        CAPTURE,
        'if hashlib.sha256(row["body"].encode()).hexdigest() != row["body_sha256"]:',
        "if False:",
    ),
    _one(
        DE_KRAKEN,
        "K12 una apertura sin zona es la de este PC",
        OPENING,
        "    if moment.tzinfo is None:\n",
        "    if False:\n",
    ),
    Mutant(
        "K13 de dos aperturas vale la primera",
        OPENING,
        (
            Edit(DE_KRAKEN, "        if len(seen) != 1:\n", "        if not seen:\n"),
            Edit(DE_KRAKEN, "        (opened[key],) = seen\n", "        opened[key] = min(seen)\n"),
        ),
    ),
    _one(
        DE_KRAKEN,
        "K14 a uno abierto después se le pide historia del desarrollo",
        INSIDE,
        "if k not in meta.opened or meta.opened[k] < development.fin]",
        "if k not in meta.opened or meta.opened[k] < corte]",
    ),
    _one(
        DE_KRAKEN,
        "K15 el mark del desarrollo es el último precio",
        INSIDE,
        'e.historico / "mark", market',
        'e.historico / "last", market',
    ),
    _one(
        DE_KRAKEN,
        "K16 el conjunto se hace antes de contar sus instrumentos",
        FEW,
        "    if totals is not None and len(inside) >= MINIMO:\n",
        "    if totals is not None:\n",
    ),
    _one(
        DE_KRAKEN,
        "K17 el nombre de un archivo puede ser una ruta",
        "test_a_capture_that_names_a_path_is_refused",
        "if not ARCHIVO.fullmatch(name)",
        "if not name",
    ),
    _one(
        DE_KRAKEN,
        "K18 la captura puede traer lo que su índice no nombra",
        "test_a_capture_with_something_else_writes_nothing",
        "if extra := sorted(files.keys() - answers.keys() - {captura.INDEX}):",
        "if extra := list[str]():",
    ),
    _one(
        DE_KRAKEN,
        "K19 un instrumento puede estar dos veces en el universo",
        TWICE,
        '    distintos("el universo", [(row["market"], row["symbol"]) for row in rows])\n',
        "    list(rows)\n",
    ),
    _one(
        DE_KRAKEN,
        "K20 un instrumento puede estar dos veces en las medidas",
        TWICE,
        '    distintos("las medidas", [(r.market, r.symbol) for r in m.resultados])\n',
        "",
    ),
    _one(
        DE_KRAKEN,
        "K21 no se mira si la captura da los contratos",
        "test_a_capture_without_its_contracts_writes_nothing",
        "    known = captura.identidades(files)",
        '    known = {("FUTURES", f"PF{s}USD"): "0.0005" for s in ("WHOLE", "A", "B", "C")}',
    ),
    _one(
        DE_KRAKEN,
        "K22 un instrumento puede quedarse sin su comisión",
        "test_a_capture_without_its_contracts_writes_nothing",
        "if (r.market, r.symbol) not in fee.identidades]:",
        "if (r.market, r.symbol) in [(None, None)]]:",
    ),
    _one(
        DE_KRAKEN,
        "K23 la captura a mano quita la del grabador",
        "test_a_capture_by_hand_does_not_replace_that_of_the_recorder",
        '        if found:\n            raise captura.CapturaNoValida("el',
        '        if False:\n            raise captura.CapturaNoValida("el',
    ),
    _one(
        DE_KRAKEN,
        "K24 la captura a mano puede ser de cualquier día",
        "test_each_answer_by_hand_is_of_the_window",
        "if not ventana.contiene(r.recibido)]",
        "if r.recibido.tzinfo is None]",
    ),
    _one(
        DE_KRAKEN,
        "K25 basta con que una respuesta a mano sea de la ventana",
        "test_each_answer_by_hand_is_of_the_window",
        "    if outside:\n",
        "    if len(outside) == len(read.respuestas):\n",
    ),
    _one(
        DE_KRAKEN,
        "K26 el registro no dice que la captura es a mano",
        "test_a_capture_by_hand_is_the_one_of_the_recorder_and_says_what_it_is",
        "    return replace(read, a_mano=True)\n",
        "    return read\n",
    ),
    _one(
        DE_KRAKEN,
        "K27 una captura a mano mal escrita rompe el programa",
        "test_a_capture_by_hand_that_is_not_whole_writes_nothing",
        "    except (OSError, ValueError, KeyError, TypeError) as error:\n",
        "    except OSError as error:\n",
    ),
)

MUTANTS = (*PROPAGACION, *RECORDER, *TAPE, *SUMMARY, *DOWNLOAD, *TOOL, *KRAKEN)

BY_TEST = re.compile(r"^(test_\w+) \| (.*)", re.DOTALL)
#: What pytest raises when a refusal does not happen, by the name that it gives itself.
NOT_RAISED = f"{pytest.fail.Exception.__module__}.{pytest.fail.Exception.__qualname__}"


def _tests(mutant: Mutant) -> list[str]:
    path = mutant.edits[0].path
    if mutant in KRAKEN:
        core = ["tests/unit/test_calibracion_nucleo.py"] if path == NUCLEO else []
        return ["tests/unit/test_calibrar_kraken.py", *core]
    if path == VELAS:
        return ["tests/db/test_calibracion_sql.py"]
    if path == CALIBRADOR:
        return ["tests/unit/test_calibrar_riesgo.py"]
    return [f"tests/unit/test_calibracion_{name}.py" for name in TESTS[path]]


def _named(failure: Failure) -> Failure:
    """A failing report with each cause under the name of its test, if it is a comparison or a
    refusal that did not happen; any other cause stays as it is, and measures nothing."""
    if failure.get("fin"):
        return failure
    test = str(failure["test"]).rsplit("::", 1)[-1].split("[", 1)[0]
    causes = []
    for cause in failure["causas"]:
        compared = cause["tipo"] == base.RULE_KIND
        accepted = cause["tipo"] == NOT_RAISED and cause["mensaje"].startswith("DID NOT RAISE")
        if compared or accepted:
            cause = {"tipo": base.RULE_KIND, "mensaje": f"{test} | {cause['mensaje']}"}
        causes.append(cause)
    return failure | {"causas": causes}


def _run(tests: list[str]) -> tuple[int, str, list[Failure]]:
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command += ["-p", "no:randomly", "-p", base.PLUGIN]
    shutil.rmtree(REPO / ".hypothesis", ignore_errors=True)  # no example of another mutant
    try:
        done = subprocess.run(
            [*command, *tests],
            cwd=REPO,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1", KBOT_CAUSAS=name),
            check=False,
        )
        return done.returncode, done.stdout, [_named(f) for f in base.read_failures(written)]
    finally:
        written.unlink(missing_ok=True)


def measure(mutant: Mutant) -> Measure:
    """The mutant put in its files, its tests, and the files as they were."""
    originals = {edit.path: edit.path.read_bytes() for edit in mutant.edits}
    texts = {path: data.decode("utf-8") for path, data in originals.items()}
    for edit in mutant.edits:
        if texts[edit.path].count(edit.old) != 1:
            return Measure("ERROR", (), "el texto que muta no está una sola vez")
        texts[edit.path] = texts[edit.path].replace(edit.old, edit.new)
    try:
        for path, text in texts.items():
            path.write_bytes(text.encode("utf-8"))
        return base.classify(*_run(_tests(mutant)), mutant.rule, "fijas")
    finally:
        for path, data in originals.items():
            path.write_bytes(data)


def _part(text: str) -> tuple[int, int]:
    i, n = (int(x) for x in text.split("/"))
    if not 1 <= i <= n:
        raise argparse.ArgumentTypeError(f"no es una parte: {text}")
    return i, n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--parte", type=_part, default=(1, 1))
    parser.add_argument("--sql", action="store_true")
    args = parser.parse_args(argv)
    if args.sql and os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    group = SQL if args.sql else MUTANTS
    unmatched = [o for o in args.only if not any(o in m.label for m in group)]
    selected = [m for m in group if not args.only or any(o in m.label for o in args.only)]
    selected = selected[args.parte[0] - 1 :: args.parte[1]]
    if unmatched or not selected:
        print(f"NO SE MIDE  no hay ningún mutante que medir {unmatched}")
        return 2
    base.RULES = BY_TEST  # classify() reads the pattern of the rules from its module
    # without any mutant every test passes, or what fails would say nothing of a mutant
    whole = base.classify(*_run(sorted({t for m in selected for t in _tests(m)})), "", "fijas")
    if whole.outcome != "ESCAPA":
        print(f"NO SE MIDE  sin ningún mutante: {whole.outcome} {whole.rules} {whole.detail}")
        return 2
    print("LÍNEA BASE  sin mutantes, todas las pruebas pasan y ninguna se omite", flush=True)
    outcomes: list[str] = []
    for mutant in selected:
        found = measure(mutant)
        outcomes.append(found.outcome)
        text = found.detail if found.outcome == "ERROR" else ", ".join(found.rules)
        print(f"{found.outcome:10} {mutant.label}  {text}", flush=True)
    print("RESUMEN  " + ", ".join(f"{o} {outcomes.count(o)}" for o in sorted(set(outcomes))))
    if "ERROR" in outcomes:
        return 2
    return 0 if set(outcomes) == {"CAZADO"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
