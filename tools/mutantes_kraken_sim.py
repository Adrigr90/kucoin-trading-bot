"""Mutation testing of the simulated with Kraken, in Python (02 §7.12.9): it puts back, one at a
time, a bug against a rule KS and checks that the test written for it fails. It works as
``tools.mutantes_kraken``, whose machinery it uses. Those of the base are the group ``kraken`` of
``tools.mutantes_riesgo_db``.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_kraken_sim [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

from tools import mutantes_kraken
from tools.mutantes_kraken import M

ORDENES, LOTE = "src/kbot/sim/ordenes.py", "src/kbot/sim/lote.py"
CAPTURA, PARAMETROS = "src/kbot/capa/captura.py", "src/kbot/capa/parametros.py"
REFERENCIA, MERCADO = "src/kbot/market/reference.py", "src/kbot/capa/mercado.py"
GRABADOR, CONJUNTO = "src/kbot/kraken/grabador.py", "src/kbot/risk/params.py"
A = "tests/unit/sim/test_apertura_heredada.py::test_"
P = "tests/unit/sim/test_contratos_de_un_paso.py::test_"
F = "tests/unit/capa/test_captura_kraken.py::test_"
S = "tests/unit/capa/test_parametros.py::test_"
X = "tests/unit/capa/test_contexto_lectura.py::test_"
C = "tests/unit/capa/test_mercado.py::test_"
G = "tests/unit/kraken/test_grabador.py::test_"
D = "tests/unit/kraken/test_comisiones.py::test_"
ALIMENTADOR, REGLAS = "src/kbot/ingest/alimentador.py", "src/kbot/market/reglas.py"
LIBRO = (
    "tests/unit/kraken/test_reglas.py::test_the_simulated_has_only_the_levels_the_checksum_vouches_for",
)
TABLAS = (F + "what_the_tables_do_not_say_alike_is_no_fee",)
OTRAS = (F + "the_other_tables_and_the_other_rows_do_not_count",)
HISTORIA = (C + "the_history_of_kraken_goes_before_its_announcements",)
ANTES = (G + "a_contract_comes_in_with_the_rates_of_the_days_before",)

MUTANTES = (
    # --- KS1: contracts of one step
    M(
        "un contrato es siempre una moneda",
        "KS1",
        REFERENCIA,
        "    return min(step, Decimal(1))\n",
        "    return Decimal(1)\n",
        (P + "only_a_fraction_of_a_coin_changes_what_a_contract_is",),
    ),
    M(
        "un contrato es siempre un paso",
        "KS1",
        REFERENCIA,
        "    return min(step, Decimal(1))\n",
        "    return step\n",
        (P + "only_a_fraction_of_a_coin_changes_what_a_contract_is",),
    ),
    M(
        "un nivel se cuenta en monedas",
        "KS1",
        LOTE,
        "int(level.qty // futuros.por_contrato)",
        "int(level.qty)",
        (P + "the_same_coins_are_taken_at_the_same_prices",),
    ),
    M(
        "un nivel se gasta más de una vez",
        "KS1",
        LOTE,
        "    return offered - int(consumo.get((libro.book_id, side, level.price), ZERO))\n",
        "    return offered\n",
        (P + "a_level_gives_only_its_whole_contracts_and_only_once",),
    ),
    # --- KS1: whatever the decimal context of the caller (F5K2-06)
    M(
        "lo que vale un contrato lo redondea quien llama",
        "KS1",
        REFERENCIA,
        "    with accounting():\n        return unit, multiplier * unit\n",
        "    return unit, multiplier * unit\n",
        (
            X + "the_product_is_exact",
            X + "the_contract_is_the_same_for_every_caller",
        ),
    ),
    M(
        "la mayor orden la redondea quien llama",
        "KS1",
        MERCADO,
        "        with accounting():  # whatever",
        "        if True:  # whatever",
        (X + "the_contract_is_the_same_for_every_caller",),
    ),
    M(
        "el límite de la tasa lo redondea quien llama",
        "KS1",
        MERCADO,
        "limit, limit.copy_negate()",
        "limit, -limit",
        (X + "the_contract_is_the_same_for_every_caller",),
    ),
    M(
        "la comisión la redondea quien llama",
        "KS1",
        CAPTURA,
        "    with accounting():  # whatever",
        "    if True:  # whatever",
        (X + "the_fee_of_the_real_tables_is_the_same_for_every_caller",),
    ),
    M(
        "una orden de contratos partidos",
        "KS1",
        MERCADO,
        "        if left != 0 or (unit == 1 and rest != 0):\n",
        "        if left != 0:\n",
        (X + "contracts_that_are_not_whole_are_not_read",),
    ),
    # --- KS1: the rates from before the recorder
    M(
        "sin las tasas de antes",
        "KS1",
        GRABADOR,
        "        if self._dias_previos:\n",
        "        if False:\n",
        ANTES,
    ),
    M(
        "se piden otra vez las que la historia no tiene",
        "KS1",
        GRABADOR,
        "            asked.previas = set()  #",
        "            asked.horas |= asked.previas - set(found)  #",
        ANTES,
    ),
    M(
        "el calendario no llega a las tasas de antes",
        "KS1",
        MERCADO,
        "    if historia is not None and historia < history:\n",
        "    if False:\n",
        HISTORIA,
    ),
    M(
        "la historia del calendario empieza en el primer anuncio",
        "KS1",
        MERCADO,
        "        history = historia\n",
        "",
        HISTORIA,
    ),
    # --- KS3: what a candle proves
    M(
        "la apertura heredada cuenta como operación",
        "KS3",
        ORDENES,
        "    if vela.apertura is not None and not",
        "    if False and not",
        (A + "a_candle_never_makes_up_a_trade_past_the_target",),
    ),
    M(
        "la apertura se mira como si fuera siempre un largo",
        "KS3",
        ORDENES,
        "not objetivo_atravesado(direccion, vela.apertura, extreme):",
        "not objetivo_atravesado(1, vela.apertura, extreme):",
        (A + "a_candle_never_makes_up_a_trade_past_the_target",),
    ),
    # --- KS6: a set is of one exchange
    M(
        "vale el conjunto de otra plaza",
        "KS6",
        PARAMETROS,
        "    if params.exchange != INSTANCE.name:\n",
        "    if False:\n",
        (S + "a_set_of_another_exchange_is_not_one_of_here",),
    ),
    M(
        "un conjunto de Kraken no dice que lo es",
        "KS6",
        CONJUNTO,
        '        if self.exchange == "kucoin":\n',
        "        if self.exchange:\n",
        (S + "a_set_says_whose_it_is_unless_it_is_kucoins",),
    ),
    M(
        "el de KuCoin cambia de huella",
        "KS6",
        CONJUNTO,
        '        if self.exchange == "kucoin":\n',
        "        if False:\n",
        (S + "a_set_says_whose_it_is_unless_it_is_kucoins",),
    ),
    # --- KS7: the fees
    M(
        "la comisión, con el nombre de Kraken y no con el nuestro",
        "KS7",
        CAPTURA,
        '        ("FUTURES", symbol): rate\n        for name, contract',
        '        ("FUTURES", name): rate\n        for name, contract',
        (F + "the_fee_is_of_the_symbols_that_the_recorder_keeps",),
    ),
    M(
        "vale la primera tabla aunque otra diga otra cosa",
        "KS7",
        CAPTURA,
        "    if len(found) != 1:\n",
        "    if not found:\n",
        TABLAS,
    ),
    M(
        "solo se compara lo que paga el tomador",
        "KS7",
        CAPTURA,
        '_SIDES: Final = ("makerFee", "takerFee")',
        '_SIDES: Final = ("takerFee", "takerFee")',
        TABLAS,
    ),
    M(
        "cuenta la tabla de la aplicación sencilla",
        "KS7",
        CAPTURA,
        'if "Linear" not in name or "Consumer" in name:',
        'if "Linear" not in name:',
        OTRAS,
    ),
    M(
        "la comisión de Kraken es la que hace el precio",
        "KS7",
        CAPTURA,
        "    _, taker = found.pop()\n",
        "    taker, _ = found.pop()\n",
        (F + "the_real_tables_say_five_hundredths",),
    ),
    M(
        "un tanto por ciento se lee como un tanto por uno",
        "KS7",
        CAPTURA,
        "        return taker.scaleb(-2)\n",
        "        return taker\n",
        (F + "the_real_tables_say_five_hundredths",),
    ),
    # --- KS4: the book
    M(
        "Kraken da por buenos los 50 niveles",
        "KS4",
        REGLAS,
        "    libro_50=False,\n",
        "    libro_50=True,\n",
        LIBRO,
    ),
    M(
        "se promete la profundidad 50",
        "KS4",
        ALIMENTADOR,
        "        if self.reglas.libro_50:\n",
        "        if True:\n",
        LIBRO,
    ),
    M(
        "se guarda el libro de 50 que nadie ha prometido",
        "KS4",
        ALIMENTADOR,
        "            if depth == 50 and not self.reglas.libro_50:\n",
        "            if False:\n",
        LIBRO,
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
