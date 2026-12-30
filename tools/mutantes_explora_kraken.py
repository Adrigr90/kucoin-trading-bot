"""Mutation testing of the evaluation over Kraken's Futures (02 §12.7.8): it puts back, one at a
time, a bug against a rule KE and checks that the test written for it fails. It works as
``tools.mutantes_kraken``, whose machinery it uses.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_explora_kraken [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

from tools import mutantes_kraken
from tools.mutantes_kraken import M

ADVERSO, EXPLORA = "src/kbot/backtest/adverso.py", "src/kbot/backtest/explora_kraken.py"
CAPTURA = "src/kbot/kraken/comisiones_publicas.py"
A = "tests/unit/backtest/test_adverso.py::test_"
E = "tests/unit/backtest/test_explora_kraken.py::test_"
A_MANO = (A + "the_scenario_by_hand",)
TABLA = (A + "the_table_of_the_reading",)
PASADO = (E + "nothing_past_the_development_is_read",)
ACTIVIDAD = (E + "the_activity_counts_the_eligible_minutes",)
APERTURAS = (E + "the_openings_are_those_kept_with_the_history",)
INFORME = (E + "the_report_says_everything",)
MARCA = (E + "mark_changes_nothing_but_the_scenario",)

MUTANTES = (
    # --- KE1: only the development
    M(
        "el lector pasa del desarrollo",
        "KE1",
        EXPLORA,
        "        if end > VALIDATION_START:\n",
        "        if False:\n",
        PASADO,
    ),
    M(
        "se pide la validación",
        "KE1",
        EXPLORA,
        "        commit,\n        DEVELOPMENT,\n",
        '        commit,\n        "validacion",\n',
        (E + "the_engine_knows_that_the_candles_inherit",),
    ),
    M(
        "cuentan los minutos anteriores a la apertura",
        "KE1",
        EXPLORA,
        "if m.candle.open_time >= opened[symbol]]",
        "if m.candle.open_time]",
        PASADO,
    ),
    # --- KE2 and KE3: the scenario
    M(
        "una compra se hace al mínimo",
        "KE2",
        ADVERSO,
        "        return max(price, *(e.high for e in seen))\n",
        "        return min(price, *(e.low for e in seen))\n",
        A_MANO,
    ),
    M(
        "una venta se hace al máximo",
        "KE2",
        ADVERSO,
        "    return min(price, *(e.low for e in seen))\n",
        "    return max(price, *(e.high for e in seen))\n",
        A_MANO,
    ),
    M(
        "la entrada no se toca",
        "KE2",
        ADVERSO,
        "    entry = at(trade.entry_minute, d, trade.entry_price)\n",
        "    entry = trade.entry_price\n",
        A_MANO,
    ),
    M(
        "la salida va por el lado de la entrada",
        "KE2",
        ADVERSO,
        "at(trade.exit_minute, -d, exit_)",
        "at(trade.exit_minute, d, exit_)",
        A_MANO,
    ),
    M(
        "un objetivo también empeora",
        "KE2",
        ADVERSO,
        "    if trade.exit_reason is not ExitReason.TARGET:",
        "    if True:",
        A_MANO,
    ),
    M(
        "un stop se queda en su nivel",
        "KE2",
        ADVERSO,
        "    if trade.exit_reason is not ExitReason.TARGET:",
        "    if trade.exit_reason not in (ExitReason.TARGET, ExitReason.STOP):",
        A_MANO,
    ),
    M(
        "la liquidación se queda en su cierre",
        "KE2",
        ADVERSO,
        "    if trade.exit_reason is not ExitReason.TARGET:",
        "    if trade.exit_reason not in (ExitReason.TARGET, ExitReason.LIQUIDATION):",
        A_MANO,
    ),
    M(
        "no se mira la marca",
        "KE2",
        ADVERSO,
        "            seen.append(mark[minute])\n",
        "            pass\n",
        (A + "a_minute_without_trades_looks_at_mark",),
    ),
    M(
        "la falta de la marca no se cuenta",
        "KE2",
        ADVERSO,
        "            missing += 1\n",
        "            pass\n",
        (A + "a_minute_without_trades_looks_at_mark",),
    ),
    M(
        "el escenario no paga comisión",
        "KE2",
        ADVERSO,
        "trade.r, costs.fee)",
        "trade.r, costs.fee * 0)",
        (A + "the_scenario_is_the_reference_and_never_better",),
    ),
    M(
        "la financiación es de horas enteras",
        "KE2",
        ADVERSO,
        "    return -((trade.entry_minute - trade.exit_minute - MINUTE) // HOUR)\n",
        "    return (trade.exit_minute + MINUTE - trade.entry_minute) // HOUR\n",
        (A + "the_funding_counts_the_hours_begun",),
    ),
    M(
        "la financiación se suma al resultado",
        "KE2",
        EXPLORA,
        "t.net_r - adverso.funding_r(t)",
        "t.net_r + adverso.funding_r(t)",
        INFORME,
    ),
    M(
        "la salida paga dos veces el deslizamiento",
        "KE3",
        ADVERSO,
        "costs.exit(d, exit_)",
        "costs.exit(d, costs.exit(d, exit_))",
        (A + "the_scenario_is_the_reference_and_never_better",),
    ),
    # --- KE4: mark is only of the scenario
    M(
        "el escenario mira last dos veces",
        "KE4",
        EXPLORA,
        "extremos(root, MARK, piece.symbol, minutes)",
        "extremos(root, LAST, piece.symbol, minutes)",
        MARCA,
    ),
    M(
        "el motor corre sobre la marca",
        "KE4",
        EXPLORA,
        "        root / LAST,\n        [(MARKET, s)",
        "        root / MARK,\n        [(MARKET, s)",
        MARCA,
    ),
    M(
        "el motor no sabe que la apertura se hereda",
        "KS3",
        EXPLORA,
        "        hereda_apertura=True,\n",
        "        hereda_apertura=False,\n",
        (E + "the_engine_knows_that_the_candles_inherit",),
    ),
    # --- KE5: what the reading is made with
    M(
        "el corte es de más del 80 %",
        "KE5",
        ADVERSO,
        "5 * traded >= 4 * eligible",
        "5 * traded > 4 * eligible",
        (A + "with_market",),
    ),
    M(
        "todos los contratos tienen mercado",
        "KE5",
        EXPLORA,
        "if activity[p.symbol].con_mercado]",
        "if activity[p.symbol]]",
        INFORME,
    ),
    M(
        "la lectura sale de todos los contratos",
        "KE5",
        EXPLORA,
        "lectura(traded, valued, evaluation.segments)",
        "lectura(evaluation.pieces, valued, evaluation.segments)",
        INFORME,
    ),
    M(
        "un minuto sin volumen tiene operaciones",
        "KE5",
        EXPLORA,
        "and c.volume > 0",
        "and c.volume >= 0",
        ACTIVIDAD,
    ),
    M(
        "un contrato es elegible antes de abrir",
        "KE5",
        EXPLORA,
        "        start = max(window.start, opened)\n",
        "        start = window.start\n",
        ACTIVIDAD,
    ),
    M(
        "el minuto a medias cuenta como entero",
        "KE5",
        EXPLORA,
        "        start += (EPOCH - start) % MINUTE",
        "        start -= (start - EPOCH) % MINUTE",
        ACTIVIDAD,
    ),
    M(
        "se lee con 99 operaciones",
        "KE5",
        ADVERSO,
        "    if len(base) < MIN_TRADES:\n",
        "    if len(base) < MIN_TRADES - 1:\n",
        TABLA,
    ),
    M(
        "una media de cero gana",
        "KE5",
        ADVERSO,
        "    if math.fsum(base) <= 0:\n",
        "    if math.fsum(base) < 0:\n",
        TABLA,
    ),
    M(
        "un escenario de cero no es frágil",
        "KE5",
        ADVERSO,
        "    if math.fsum(scenario) <= 0:\n",
        "    if math.fsum(scenario) < 0:\n",
        TABLA,
    ),
    M(
        "bastan dos tramos",
        "KE5",
        ADVERSO,
        "MIN_FOLDS: Final = 3",
        "MIN_FOLDS: Final = 2",
        TABLA,
    ),
    M(
        "un tramo de cero es positivo",
        "KE5",
        ADVERSO,
        "for f in folds if math.fsum(f) > 0)",
        "for f in folds if math.fsum(f) >= 0)",
        TABLA,
    ),
    M(
        "basta con uno de los indicadores",
        "KE5",
        ADVERSO,
        "all(i > 0 for i in indicators)",
        "any(i > 0 for i in indicators)",
        TABLA,
    ),
    M(
        "un indicador de cero es estable",
        "KE5",
        ADVERSO,
        "all(i > 0 for i in indicators)",
        "all(i >= 0 for i in indicators)",
        TABLA,
    ),
    M(
        "una racha larga son muchas pruebas",
        "KE5",
        ADVERSO,
        "BLOCKS: Final = (1, 4, 13)",
        "BLOCKS: Final = (1, 1, 1)",
        (A + "a_long_streak_is_not_many_proofs",),
    ),
    M(
        "una semana sin operaciones no cuenta",
        "KE5",
        ADVERSO,
        "    return [math.fsum(v) for v in sums.values()]\n",
        "    return [math.fsum(v) for v in sums.values() if v]\n",
        (A + "the_weeks_without_trades_are_zeros",),
    ),
    M(
        "el último bloque corto se tira",
        "KE5",
        ADVERSO,
        "for i in range(0, len(weeks), size)]",
        "for i in range(0, len(weeks) - size + 1, size)]",
        (A + "the_indicator_by_hand",),
    ),
    # --- KE6: what the report comes from
    M(
        "la respuesta de los contratos no se comprueba",
        "KE6",
        EXPLORA,
        '        if path.with_suffix(".sha256").read_text("ascii").strip() != found:\n',
        "        if not found:\n",
        APERTURAS,
    ),
    M(
        "dos aperturas distintas valen",
        "KE6",
        EXPLORA,
        "if opened.setdefault(symbol, moment.astimezone(UTC)) != moment:",
        "if opened.setdefault(symbol, moment.astimezone(UTC)) is None:",
        APERTURAS,
    ),
    M(
        "una captura sin un contrato vale",
        "KE6",
        EXPLORA,
        '        raise EntradaNoValida(f"la captura no tiene la comisión de {missing}")\n',
        "        symbols = [s for s in symbols if s not in missing]\n",
        (E + "the_capture_has_the_fee_of_every_contract",),
    ),
    M(
        "una captura se escribe sobre otra",
        "KE6",
        CAPTURA,
        "    folder.mkdir(parents=True)",
        "    folder.mkdir(parents=True, exist_ok=True)",
        (E + "the_capture_has_the_fee_of_every_contract",),
    ),
    M(
        "la captura no se conserva entera",
        "KE6",
        EXPLORA,
        "    for name, body in files.items():\n",
        "    for name, body in list(files.items())[:2]:\n",
        (E + "the_whole_capture_is_kept_and_is_the_one_it_says",),
    ),
    M(
        "una captura guardada no se comprueba",
        "KE6",
        EXPLORA,
        "        if captura_de(target) != files:\n",
        "        if not files:\n",
        (E + "the_whole_capture_is_kept_and_is_the_one_it_says",),
    ),
    M(
        "sin versión también hay informe",
        "KE6",
        EXPLORA,
        "        return 2\n",
        '        commit = "0" * 40\n',
        (E + "from_the_command_line",),
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
