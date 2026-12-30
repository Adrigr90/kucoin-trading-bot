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
CUENTAS, PLAZA = "src/kbot/kraken/cuentas.py", "src/kbot/capa/contraste_plaza.py"
CONTRASTE = "tools/contraste_kraken.py"
Q = "tests/unit/kraken/test_cuentas.py"
R = "tests/unit/capa/test_recorrido_plaza.py::test_"
T = "tests/unit/test_contraste_kraken.py::test_"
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
    # --- KS2 and KS8: the comparison with what Kraken charges and liquidates
    M(
        "Kraken cobra la hora entera",
        "KS2",
        CUENTAS,
        "held += now.contratos * Fraction(end - start, HORA)",
        "held += now.contratos",
        (Q,),
    ),
    M(
        "el tramo cuenta los contratos de después",
        "KS2",
        CUENTAS,
        "held += now.contratos *",
        "held += following.contratos *",
        (Q,),
    ),
    M(
        "se cobra la tasa sin el multiplicador",
        "KS2",
        CUENTAS,
        "    x = direccion * Fraction(multiplicador)\n",
        "    x = direccion * Fraction(1)\n",
        (Q,),
    ),
    M(
        "un corto paga lo que cobra",
        "KS2",
        CUENTAS,
        "    x = direccion * Fraction(multiplicador)\n",
        "    x = Fraction(multiplicador)\n",
        (Q,),
    ),
    M(
        "los pagos de signo opuesto se cancelan",
        "KS2",
        CUENTAS,
        "return sum((abs(h.diferencia) for h in self.horas), CERO)",
        "return abs(sum((h.diferencia for h in self.horas), CERO))",
        (Q,),
    ),
    M(
        "una hora sin tasa vale cero",
        "KS2",
        CUENTAS,
        "    if found is None:\n        raise SinMedir(FALTA_TASA)\n",
        "    if found is None:\n        return Tasa(hora, Decimal(0), Decimal(0))\n",
        (Q,),
    ),
    M(
        "otra tasa relativa vale",
        "KS2",
        CUENTAS,
        "if paid is not None and paid.tasa != rate.relativa:",
        "if False:",
        (Q,),
    ),
    M(
        "el mantenimiento, siempre sobre la entrada",
        "KS8",
        CUENTAS,
        "value if lectura.sobre_el_mark else self.nocional",
        "self.nocional",
        (Q,),
    ),
    M(
        "la financiación nunca sale del margen",
        "KS8",
        CUENTAS,
        "        if lectura.en_el_margen:\n            equity -=",
        "        if False:\n            equity -=",
        (Q,),
    ),
    M(
        "lo devengado no baja con la reducción",
        "KS8",
        CUENTAS,
        "                accrued *= Fraction(current.contratos, before.contratos)\n",
        "                pass\n",
        (Q,),
    ),
    M(
        "solo se mira en los extremos",
        "KS8",
        CUENTAS,
        "        return start + (end - start) * a / (a - b)\n",
        "        return Fraction(end)\n",
        (Q,),
    ),
    M(
        "tocar el mantenimiento no liquida",
        "KS8",
        CUENTAS,
        "    if a <= 0:\n        return Fraction(start)\n    if b <= 0:\n",
        "    if a < 0:\n        return Fraction(start)\n    if b < 0:\n",
        (Q,),
    ),
    M(
        "un minuto sin marks se da por bueno",
        "KS8",
        CUENTAS,
        "account.holgura(reading, mmr, p, t) <= 0 for p in values",
        "False for p in values",
        (Q,),
    ),
    M(
        "un minuto sin marks no mira el modelo",
        "KS8",
        CUENTAS,
        "if not price.cierto and any(_del_modelo(vida, state, p) <= 0 for p in values):",
        "if False:",
        (Q,),
    ),
    M(
        "no importa salirse del tramo",
        "KS8",
        CUENTAS,
        "        if left:  # another",
        "        if False:  # another",
        (Q,),
    ),
    M(
        "lo discutible se da por bueno",
        "KS8",
        CUENTAS,
        "    if apart:\n        return Liquidaciones(Juicio.DISCUTIBLE",
        "    if False:\n        return Liquidaciones(Juicio.DISCUTIBLE",
        (Q,),
    ),
    M(
        "una rama puede ir hacia atrás",
        "KS8",
        PLAZA,
        "        at = max(at, ns(event.instante))\n",
        "        at = ns(event.instante)\n",
        (R + "a_branch_never_goes_back",),
    ),
    M(
        "no se dice cuándo liquidó el modelo",
        "KS8",
        PLAZA,
        "            liquidated = at\n",
        "            liquidated = None\n",
        (R + "a_liquidation_says_when",),
    ),
    M(
        "el pago cuenta los contratos de después",
        "KS2",
        PLAZA,
        "paid.append(Cobro(hour, before,",
        "paid.append(Cobro(hour, 0,",
        (R + "a_payment_and_the_target_are_what_the_ledger_did",),
    ),
    M(
        "los cobros de una vida abierta no se cortan",
        "KS8",
        PLAZA,
        "paid = [c for c in paid if c.hora <= visto]",
        "paid = list(paid)",
        (R + "an_open_life_ends_where_it_is_looked_at",),
    ),
    M(
        "una vida abierta se liquida en el futuro",
        "KS8",
        PLAZA,
        "liquidated = liquidated if liquidated is not None and liquidated <= visto else None",
        "pass",
        (R + "an_end_after_what_is_looked_at_has_not_come",),
    ),
    M(
        "una vida abierta se mira sin esperar al minuto",
        "KS8",
        PLAZA,
        "seen = min(end, ns(processed or first), ns(judged))",
        "seen = min(end, ns(processed or first))",
        (R + "an_open_life_is_looked_at_while_there_are_rates",),
    ),
    M(
        "una vida abierta se mira sin esperar a la tasa",
        "KS8",
        PLAZA,
        "seen = min(end, ns(processed or first), ns(judged))",
        "seen = min(ns(processed or first), ns(judged))",
        (R + "an_open_life_is_looked_at_while_there_are_rates",),
    ),
    M(
        "una venta se compara con el ask",
        "KS4",
        PLAZA,
        "best = self.ask if self.compra else self.bid",
        "best = self.ask",
        (R + "an_execution_is_far_beyond_one_per_cent",),
    ),
    M(
        "sin su libro no está lejos",
        "KS4",
        PLAZA,
        "        if best is None:\n            return None\n",
        "        if best is None:\n            return False\n",
        (R + "an_execution_is_far_beyond_one_per_cent",),
    ),
    M(
        "una tasa tocada se usa",
        "KS2",
        CONTRASTE,
        'if hashlib.sha256(text).hexdigest() != path.with_suffix(".sha256").read_text().strip():',
        "if False:",
        (T + "a_rate_that_changed_is_not_used",),
    ),
    M(
        "dos respuestas distintas valen",
        "KS2",
        CONTRASTE,
        "if found.setdefault(rate.hora, rate) != rate:",
        "if found.setdefault(rate.hora, rate) is None:",
        (T + "a_rate_that_changed_is_not_used",),
    ),
    M(
        "una vida sin soltar es definitiva",
        "KS2",
        CONTRASTE,
        "    if situacion.cerrada is None or not situacion.soltada:\n",
        "    if situacion.cerrada is None:\n",
        (T + "a_life_is_final_when_nothing_can_change_it",),
    ),
    M(
        "no se espera a una tasa sin publicar",
        "KS2",
        CONTRASTE,
        "    return not waits or now - situacion.cerrada >= PLAZO\n",
        "    return True\n",
        (T + "a_life_is_final_when_nothing_can_change_it",),
    ),
    M(
        "la ventana concluye con vidas sin acabar",
        "KS2",
        CONTRASTE,
        "        if waiting:\n",
        "        if False:\n",
        (T + "a_window_concludes_after_its_thirty_days",),
    ),
    M(
        "la ventana concluye con demasiadas sin medir",
        "KS2",
        CONTRASTE,
        "if lost <= SIN_MEDIR_MAXIMO * len(inside):",
        "if True:",
        (T + "a_window_with_too_many_lost_goes_on_until_they_are_few",),
    ),
    M(
        "las que no se midieron cuentan como cero",
        "KS2",
        CONTRASTE,
        "        fees = sum((Fraction(v.comisiones) for v in self.medidas), Fraction(0))\n",
        "        fees = sum((Fraction(v.comisiones) for v in self.vidas), Fraction(0))\n",
        (T + "the_model_is_changed_beyond_five_per_cent_of_the_fees",),
    ),
    M(
        "una vida que falla no queda en el censo",
        "KS2",
        CONTRASTE,
        '            seen[one.reserva] = fallida(one, f"no se pudo medir: {_linea(why)}", now)\n',
        "",
        (T + "a_life_that_fails_is_in_the_report_until_it_is_measured",),
    ),
    M(
        "lo que no se puede rehacer todavía no está",
        "KS2",
        CONTRASTE,
        '            seen[one.reserva] = fallida(one, "todavía no se puede rehacer", now)\n',
        "            del seen[one.reserva]\n",
        (T + "a_life_that_cannot_be_replayed_yet_is_one_of_them",),
    ),
    M(
        "una vida que falla se da por perdida enseguida",
        "KS2",
        CONTRASTE,
        " and now - one.cerrada >= PLAZO\n",
        "\n",
        (T + "a_failure_of_a_recent_life_is_waited_for",),
    ),
    M(
        "un censo sin acabar vale",
        "KS2",
        CONTRASTE,
        "    if not censo.completo:\n",
        "    if False:\n",
        (T + "a_measure_that_does_not_end_concludes_nothing",),
    ),
    M(
        "el censo no se empieza sin acabar",
        "KS2",
        CONTRASTE,
        "    escribe_censo(folder, censo, {})\n",
        "",
        (T + "a_measure_that_does_not_end_concludes_nothing",),
    ),
    M(
        "la conclusión de antes sigue en el censo",
        "KS2",
        CONTRASTE,
        '        said |= {"hecho": now.isoformat(), "completo": False, "vidas": {}}\n',
        "",
        (T + "a_measure_that_does_not_begin_leaves_no_conclusion_of_before",),
    ),
    M(
        "la conclusión de antes sigue en el informe",
        "KS2",
        CONTRASTE,
        '    _escribe(\n        folder / "informe.md",\n        "# Lo',
        '    str(\n        folder / "informe.md") + str(\n        "# Lo',
        (T + "a_measure_that_does_not_begin_leaves_no_conclusion_of_before",),
    ),
    M(
        "un censo que no lo es, de otra cuenta",
        "KS2",
        CONTRASTE,
        "    return found if type(found) is int else None\n",
        "    return found if type(found) is int else -1\n",
        (T + "the_measure_of_another_account_or_over_a_broken_census",),
    ),
    M(
        "se empieza después de leer la configuración",
        "KS2",
        CONTRASTE,
        "        empieza(given.carpeta, given.cuenta, now)\n",
        "",
        (T + "a_measure_that_does_not_begin_leaves_no_conclusion_of_before",),
    ),
    M(
        "no se miran los archivos que sobran",
        "KS2",
        CONTRASTE,
        "        if unknown := files.keys() - lives.keys():\n",
        "        if unknown := set[str]():\n",
        (T + "the_folder_is_what_its_census_says",),
    ),
    M(
        "lo discutible sale con lo acreditado",
        "KS8",
        CONTRASTE,
        '    ("acreditadas", Juicio.ACREDITADA),\n',
        '    ("acreditadas", None),\n',
        (T + "the_report_separates_the_groups",),
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
