"""Mutation testing of Kraken's recorder (02 §7.10.10 and §7.10.11): it puts back, one at a time, a
bug against a rule KR and checks that the test written for it fails.

Each mutant names the tests that have to catch it, and only those run. It is caught if at least
one fails and every failure is of an assertion, or of an error that was expected and did not come;
any other cause (a mutant that does not even run) measures nothing. The tests named pass before
and after without mutants. It ends with 2 if something measured nothing, with 1 if a mutant
escapes, and with 0 otherwise.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_kraken [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PRUEBAS = "tests/unit/kraken/"
DE_UNA_PRUEBA = re.compile(r"^(AssertionError|assert |Failed: DID NOT RAISE)")


@dataclass(frozen=True)
class M:
    nombre: str
    regla: str
    archivo: str
    antes: str
    despues: str
    pruebas: tuple[str, ...]

    @property
    def ruta(self) -> Path:
        return REPO / self.archivo


LIBRO, TRADUCTOR = "src/kbot/kraken/libro.py", "src/kbot/kraken/traductor.py"
WS, REST = "src/kbot/kraken/ws.py", "src/kbot/kraken/rest.py"
HERRAMIENTA = "tools/comprueba_libros.py"
GRABADOR, REFERENCIA = "src/kbot/kraken/grabador.py", "src/kbot/kraken/referencia.py"
CONTRASTE, NUCLEO = "src/kbot/ingest/contraste.py", "src/kbot/ingest/core.py"
VELAS, MARKS = "src/kbot/market/last_candles.py", "src/kbot/market/mark_candles.py"
ALIMENTO = "src/kbot/ingest/alimento.py"
T, F, W, R, C = (
    f"{PRUEBAS}test_{name}.py::test_"
    for name in ("traductor", "traductor_fallos", "ws", "rest", "comprueba_libros")
)
G, X, Q, J = (
    f"{PRUEBAS}test_{name}.py::test_" for name in ("grabador", "referencia", "reglas", "corriente")
)

MUTANTES = (
    # --- KR1: what may go out
    M(
        "un ping con más cosas",
        "KR1",
        WS,
        '        if set(message) != {"method", "req_id"}:',
        "        if False:",
        (W + "nothing_else_goes",),
    ),
    M(
        "un mensaje con un token",
        "KR1",
        WS,
        'or set(message) != {"method", "req_id", "params"}:',
        "or not isinstance(message.get('params'), dict):",
        (W + "nothing_else_goes",),
    ),
    M(
        "cualquier canal",
        "KR1",
        WS,
        '    "ticker": None,\n}',
        '    "ticker": None,\n    "executions": None,\n}',
        (W + "nothing_else_goes",),
    ),
    M(
        "campos de más en una suscripción",
        "KR1",
        WS,
        "    if set(params) != fields:",
        "    if not fields <= set(params):",
        (W + "nothing_else_goes",),
    ),
    M(
        "otra clase de activo",
        "KR1",
        WS,
        '    if params["asset_class"] != "derivatives":',
        "    if False:",
        (W + "nothing_else_goes",),
    ),
    M(
        "varios contratos en un mensaje",
        "KR1",
        WS,
        "    if not isinstance(names, list) or len(names) != 1 or",
        "    if not isinstance(names, list) or not names or",
        (W + "nothing_else_goes",),
    ),
    M(
        "la lista blanca de mensajes no se mira al enviar",
        "KR1",
        REST,
        "        comprueba_peticion(request)\n        return",
        "        return",
        (R + "the_guard_is_under_every_client_and_a_refusal_never_goes_out",),
    ),
    M(
        "otro método",
        "KR1",
        REST,
        '    if request.method != "GET":',
        "    if False:",
        (R + "no_other_method_goes",),
    ),
    M(
        "una cabecera cualquiera",
        "KR1",
        REST,
        "    if others:  #",
        "    if False:  #",
        (R + "no_header_of_a_key_goes",),
    ),
    M(
        "la conexión sigue una redirección",
        "KR1",
        WS,
        "_open_connection = SinDesvios",
        "_open_connection = websocket_connect",
        (W + "a_redirect_is_not_followed",),
    ),
    M(
        "la conexión usa el proxy del entorno",
        "KR1",
        WS,
        "                proxy=None,  #",
        "                proxy=True,  #",
        (W + "no_proxy_of_the_environment_is_used",),
    ),
    M(
        "cualquier Host",
        "KR1",
        REST,
        "    if hosts != [url.host]:  #",
        "    if False:  #",
        (R + "the_host_is_that_of_the_address_and_said_once",),
    ),
    M(
        "un Host repetido",
        "KR1",
        REST,
        "    if hosts != [url.host]:  #",
        "    if set(hosts) != {url.host}:  #",
        (R + "the_host_is_that_of_the_address_and_said_once",),
    ),
    M(
        "un cuerpo preparado",
        "KR1",
        REST,
        'if not isinstance(request.stream, httpx.ByteStream) or b"".join(request.stream):',
        "if not isinstance(request.stream, httpx.ByteStream):",
        (R + "a_body_does_not_go",),
    ),
    M(
        "un cuerpo por partes",
        "KR1",
        REST,
        'if not isinstance(request.stream, httpx.ByteStream) or b"".join(request.stream):',
        'if isinstance(request.stream, httpx.ByteStream) and b"".join(request.stream):',
        (R + "a_body_does_not_go",),
    ),
    M(
        "una extensión que cambia la ruta",
        "KR1",
        REST,
        '    if set(request.extensions) - {"timeout"}:  #',
        "    if False:  #",
        (R + "nothing_changes_the_address_behind_the_guard",),
    ),
    M(
        "un parámetro repetido",
        "KR1",
        REST,
        "if name not in route.params or name in seen:",
        "if name not in route.params:",
        (R + "no_other_address_goes",),
    ),
    M(
        "un valor cualquiera",
        "KR1",
        REST,
        "        if not _VALORES[name].fullmatch(value):",
        "        if False:",
        (R + "no_other_address_goes",),
    ),
    M(
        "las cookies vuelven",
        "KR1",
        REST,
        "cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),",
        "cookies=CookieJar(),",
        (R + "no_cookie_comes_back",),
    ),
    # --- KR2 and SK1: the checksum
    M(
        "un libro sin mirar su suma",
        "KR2",
        TRADUCTOR,
        "        if state.libro.suma() != state.suma:",
        "        if False:",
        (
            T + "a_wrong_checksum_gives_an_invalid_book_and_asks_for_it_again",
            T + "the_checksum_is_checked_also_when_the_book_goes_by_its_turn",
        ),
    ),
    M(
        "un libro roto no se dice",
        "KR2",
        TRADUCTOR,
        "                out.mensajes.append(self._obu(state, depth, None, None))",
        "                pass",
        (T + "a_wrong_checksum_gives_an_invalid_book_and_asks_for_it_again",),
    ),
    M(
        "un libro roto no se vuelve a pedir",
        "KR2",
        TRADUCTOR,
        "        out.repetir.append(state.contrato.nombre)",
        "        pass",
        (T + "a_wrong_checksum_gives_an_invalid_book_and_asks_for_it_again",),
    ),
    M(
        "un libro roto sigue con los cambios que llegan",
        "KR2",
        TRADUCTOR,
        "        if not snapshot and state.libro is None:\n            return",
        "        if False:\n            return",
        (T + "a_wrong_checksum_gives_an_invalid_book_and_asks_for_it_again",),
    ),
    M(
        "la conexión nueva sigue con el libro de la anterior",
        "KR2",
        TRADUCTOR,
        "            state.libro, state.pendiente = None, False\n"
        "            state.dados.clear()\n\n",
        "            state.dados.clear()\n\n",
        (T + "a_new_connection_starts_every_book_again",),
    ),
    M(
        "la suma no mira los decimales del contrato",
        "KR2",
        LIBRO,
        'fraction.ljust(decimales, "0")',
        "fraction",
        (T + "the_checksum_is_of_the_number_and_not_of_how_it_is_written",),
    ),
    M(
        "lo que cae fuera de la profundidad se queda",
        "KR2",
        LIBRO,
        "        if len(self.precios) > profundidad:",
        "        if False:",
        (T + "a_level_that_fell_out_never_comes_back_stale",),
    ),
    # --- KR3: the pace and the end of each second
    M(
        "sin el libro del final del segundo",
        "KR3",
        TRADUCTOR,
        "        if state.libro is not None and state.pendiente and later:",
        "        if False:",
        (
            T + "the_change_of_second_is_the_only_exception_to_the_pace",
            F + "without_faults_the_book_at_the_end_of_each_second_is_exact",
        ),
    ),
    M(
        "el libro pendiente sale con cualquier hora nueva",
        "KR3",
        TRADUCTOR,
        "hora // SEGUNDO_NS > state.hora_ns // SEGUNDO_NS",
        "hora > state.hora_ns",
        (
            T + "a_book_waits_for_its_turn_and_then_goes_with_the_last_change",
            F + "a_depth_is_given_once_every_100_ms_at_most_but_for_the_end_of_a_second",
        ),
    ),
    M(
        "sin esperar los 100 ms",
        "KR3",
        TRADUCTOR,
        "        if state.emitido is None or at - state.emitido >= ENTRE_LIBROS:",
        "        if True:",
        (T + "a_book_waits_for_its_turn_and_then_goes_with_the_last_change",),
    ),
    M(
        "a los 100 ms justos todavía espera",
        "KR3",
        TRADUCTOR,
        "(state.emitido is None or now - state.emitido >= ENTRE_LIBROS)",
        "(state.emitido is None or now - state.emitido > ENTRE_LIBROS)",
        (T + "the_change_of_second_is_the_only_exception_to_the_pace",),
    ),
    M(
        "un libro igual sale otra vez",
        "KR3",
        TRADUCTOR,
        "            if state.dados.get(depth) == (bids, asks):",
        "            if False:",
        (T + "a_change_beyond_the_levels_given_gives_no_book",),
    ),
    # --- KR4: the numbers of the book
    M(
        "C es la hora, aunque se repita",
        "KR4",
        TRADUCTOR,
        "state.secuencia = max(state.hora_ns, state.secuencia + 1)",
        "state.secuencia = state.hora_ns",
        (F + "with_faults_every_valid_book_is_one_that_kraken_had",),
    ),
    M(
        "P retrocede con el cambio",
        "KR4",
        TRADUCTOR,
        "max(hora, state.hora_ns), suma, True",
        "hora, suma, True",
        (T + "a_change_whose_time_goes_back_is_applied_and_counted",),
    ),
    M(
        "un retroceso no se cuenta",
        "KR4",
        TRADUCTOR,
        "            out.retrocesos += 1",
        "            pass",
        (T + "a_change_whose_time_goes_back_is_applied_and_counted",),
    ),
    # --- KR5: the trades
    M(
        "un salto no se dice",
        "KR5",
        TRADUCTOR,
        "and number != state.trade_id + 1:",
        "and False:",
        (T + "a_lost_trade_is_seen_and_its_minute_has_no_candle",),
    ),
    M(
        "tras un salto la vela sigue",
        "KR5",
        TRADUCTOR,
        "            before = state.vela = None",
        "            pass",
        (
            T + "a_lost_trade_is_seen_and_its_minute_has_no_candle",
            F + "a_lost_trade_never_leaves_a_candle_that_passes_for_whole",
        ),
    ),
    M(
        "una operación repetida cuenta dos veces",
        "KR5",
        TRADUCTOR,
        "        if state.trade_id is not None and number <= state.trade_id:",
        "        if state.trade_id is not None and number < state.trade_id:",
        (T + "a_trade_sent_again_counts_once",),
    ),
    M(
        "la vela abre en su primera operación",
        "KR6",
        TRADUCTOR,
        "_Vela(minute, before[1], before[1], before[1], before[1])",
        "_Vela(minute, price, price, price, price)",
        (T + "the_candle_opens_at_the_close_of_the_minute_before",),
    ),
    M(
        "una vela después de un hueco en su minuto",
        "KR6",
        TRADUCTOR,
        "            if before is not None and before[0] < minute and not stale:",
        "            if before is not None and not stale:",
        (T + "a_lost_trade_is_seen_and_its_minute_has_no_candle",),
    ),
    M(
        "dos velas con la misma hora",
        "KR6",
        TRADUCTOR,
        "    state.vela_ns = max(candle.hora, (state.vela_ns // 1000 + 1) * 1000)",
        "    state.vela_ns = max(candle.hora, state.vela_ns)",
        (T + "the_candle_with_every_trade_is_the_one_that_is_kept",),
    ),
    M(
        "una vela un ns después, y no un µs",
        "KR6",
        TRADUCTOR,
        "    state.vela_ns = max(candle.hora, (state.vela_ns // 1000 + 1) * 1000)",
        "    state.vela_ns = max(candle.hora, state.vela_ns + 1)",
        (T + "the_candle_with_every_trade_is_the_one_that_is_kept",),
    ),
    # --- KR12: the numbers and the times
    M(
        "los números, por coma flotante",
        "KR12",
        TRADUCTOR,
        "parse_float=str, parse_int=str",
        "parse_float=lambda x: str(float(x)), parse_int=str",
        (T + "a_number_is_never_a_float_nor_an_exponent",),
    ),
    M(
        "el mark sin sus ns",
        "KR12",
        TRADUCTOR,
        '"ns": hora, "mp"',
        '"ns": hora // 1_000_000 * 1_000_000, "mp"',
        (T + "the_mark_goes_with_its_time_and_without_an_index",),
    ),
    M(
        "un precio que no es un número",
        "KR12",
        LIBRO,
        "    if _numero(text) <= 0:",
        "    if False:",
        (T + "a_mark_that_is_no_number_is_an_anomaly",),
    ),
    # --- KR9: the funding of the ticker
    M(
        "la tasa es de la hora siguiente",
        "KR9",
        TRADUCTOR,
        "timedelta(seconds=until // SEGUNDO_NS) - timedelta(hours=1)",
        "timedelta(seconds=until // SEGUNDO_NS)",
        (T + "the_funding_goes_with_the_hour_in_which_it_rules",),
    ),
    M(
        "una tasa que no acaba en punto",
        "KR9",
        TRADUCTOR,
        "        if until % HORA_NS:",
        "        if False:",
        (T + "a_funding_that_cannot_be_read_is_an_anomaly_and_not_a_rate",),
    ),
    M(
        "una tasa que no es un número",
        "KR12",
        TRADUCTOR,
        "            valor=finito(value),",
        "            valor=str(value),",
        (T + "a_funding_that_cannot_be_read_is_an_anomaly_and_not_a_rate",),
    ),
    # --- the connection
    M(
        "conectada sin todas las respuestas",
        "KR2",
        WS,
        "                elif not items and not self._hecho:",
        "                if not self._hecho:",
        (W + "it_is_connected_only_with_every_answer",),
    ),
    M(
        "una respuesta que no llega no importa",
        "KR2",
        WS,
        "            if enviadas and now >= limite:",
        "            if False:",
        (W + "it_is_connected_only_with_every_answer",),
    ),
    M(
        "el silencio no corta",
        "KR13",
        WS,
        "            if now - ultimo >= self._silencio:",
        "            if False:",
        (W + "every_failure_is_a_disconnection_and_it_tries_again",),
    ),
    M(
        "sin el pong no corta",
        "KR13",
        WS,
        "            if pong_limite is not None and now >= pong_limite:",
        "            if False:",
        (W + "every_failure_is_a_disconnection_and_it_tries_again",),
    ),
    M(
        "caída desde que se nota y no desde la última prueba de vida",
        "KR13",
        WS,
        "                down_since = self._viva or self._wall.now()",
        "                down_since = self._wall.now()",
        (W + "it_is_down_since_its_last_proof_of_life",),
    ),
    M(
        "un libro roto se pide sin parar",
        "KR2",
        WS,
        "        return self._repetir[s.nombre].desde <= now",
        "        return True",
        (W + "a_repetition_waits_for_its_time",),
    ),
    M(
        "la espera de un libro roto no crece",
        "KR2",
        WS,
        "state.fallos, state.ultimo, state.desde = state.fallos + 1, now, now + wait",
        "state.fallos, state.ultimo, state.desde = 1, now, now + wait",
        (W + "a_book_that_keeps_breaking_waits_ever_longer",),
    ),
    M(
        "un cambio pide lo nuevo antes de dejar lo viejo",
        "KR1",
        WS,
        '        if leave:\n            return "unsubscribe", leave\n',
        "        new = [s for s in self._pedidas if s not in confirmadas]\n        if new:\n"
        '            return "subscribe", new\n        if leave:\n'
        '            return "unsubscribe", leave\n',
        (W + "a_change_takes_away_first_and_is_said_once",),
    ),
    # --- the requests
    M(
        "un 503 es una respuesta",
        "KR1",
        REST,
        "            if status == 429 or status >= 500:",
        "            if status == 429:",
        (R + "a_refusal_stops_everyone_for_ever_longer",),
    ),
    M(
        "un error con un 200 es una respuesta",
        "KR9",
        REST,
        'or data.get("result", "success") != "success":',
        "or False:",
        (R + "what_is_not_the_data_is_an_error_and_is_not_asked_again",),
    ),
    M(
        "sin límite de peticiones por segundo",
        "KR1",
        REST,
        "            await self.limitador.acquire(route.weight)",
        "            pass",
        (R + "five_a_second_and_the_sixth_waits",),
    ),
    # --- SK1: the comparison of two connections
    M(
        "se compara una hora sin cerrar",
        "SK1",
        HERRAMIENTA,
        "        hasta = min(one.hora, other.hora) - MARGEN_NS",
        "        hasta = max(one.hora, other.hora) - MARGEN_NS",
        (C + "the_same_time_with_another_prefix_is_no_difference",),
    ),
    M(
        "se compara sin esperar el margen",
        "SK1",
        HERRAMIENTA,
        "        hasta = min(one.hora, other.hora) - MARGEN_NS",
        "        hasta = min(one.hora, other.hora)",
        (C + "the_end_of_the_capture_makes_nothing_comparable",),
    ),
    M(
        "el grupo de un snapshot se compara",
        "SK1",
        HERRAMIENTA,
        "        state.hora = hora if state.hora is None else max(hora, state.hora)",
        "        state.hora = hora if state.hora is None else max(hora, state.hora)\n"
        "        state.abierto = True",
        (C + "a_book_asked_for_again_starts_the_comparison_again",),
    ),
    M(
        "un retroceso no aparta lo que espera",
        "SK1",
        HERRAMIENTA,
        "        self._fuera[contrato].append((desde, hasta))",
        "        pass",
        (C + "a_time_that_goes_back_takes_away_what_was_compared",),
    ),
    M(
        "un retroceso no retira lo ya comparado",
        "SK1",
        HERRAMIENTA,
        "        self.medidas[contrato].retira(desde, hasta)",
        "        pass",
        (C + "a_time_that_goes_back_takes_away_what_was_compared",),
    ),
    M(
        "una diferencia no se dice",
        "SK1",
        HERRAMIENTA,
        "                medida.en_distintos.append(hora)",
        "                medida.en_iguales.append(hora)",
        (C + "a_change_lost_beyond_the_checksum_is_a_difference",),
    ),
    # --- F5-K1b: the service
    M(
        "en S1 basta con un tick",
        "KR6",
        VELAS,
        "                exact_differences(rest, ws) if exact else "
        "price_differences(rest, ws, tick)",
        "                price_differences(rest, ws, tick)",
        (Q + "in_s1_a_tenth_of_a_tick_is_a_disagreement_only_with_the_rule_of_kraken",),
    ),
    M(
        "el volumen no decide",
        "KR6",
        VELAS,
        '    names = ("open", "high", "low", "close", "volume")',
        '    names = ("open", "high", "low", "close")',
        (Q + "in_s1_a_tenth_of_a_tick_is_a_disagreement_only_with_the_rule_of_kraken",),
    ),
    M(
        "el núcleo decide con la regla de KuCoin",
        "KR6",
        NUCLEO,
        "                exact=self.reglas.vela_exacta,",
        "                exact=False,",
        (G + "a_lost_trade_seen_too_late_leaves_its_minute_in_disagreement",),
    ),
    M(
        "el turnover propio con otro volumen",
        "KR6",
        GRABADOR,
        "            elif own is not None and own.volume == vela.volume:",
        "            elif own is not None:",
        (G + "a_lost_trade_seen_too_late_leaves_its_minute_in_disagreement",),
    ),
    M(
        "los decimales de un paso, redondeado por quien pregunta",
        "KR12",
        REFERENCIA,
        "    _, digits, exponent = paso.as_tuple()",
        "    _, digits, exponent = paso.normalize().as_tuple()",
        (X + "the_numbers_of_a_contract_do_not_depend_on_who_asks",),
    ),
    M(
        "los decimales de un paso cuentan sus ceros",
        "KR12",
        REFERENCIA,
        "    return max(0, -exponent - zeros)",
        "    return max(0, -exponent)",
        (X + "the_decimals_of_a_step",),
    ),
    M(
        "el paso de cantidad, con la cuenta de quien pregunta",
        "KR12",
        REFERENCIA,
        "    return Decimal((0, (1,), -precision))",
        "    return Decimal(1).scaleb(-precision)",
        (X + "the_numbers_of_a_contract_do_not_depend_on_who_asks",),
    ),
    M(
        "el apalancamiento, de una división redondeada",
        "KR12",
        REFERENCIA,
        "    return under // over",
        "    return int(1 / initial)",
        (X + "the_numbers_of_a_contract_do_not_depend_on_who_asks",),
    ),
    M(
        "el apalancamiento se redondea hacia arriba",
        "KR12",
        REFERENCIA,
        "    return under // over",
        "    return -(-under // over)",
        (X + "the_leverage_is_the_whole_part_of_the_exact_ratio",),
    ),
    M(
        "un turnover sin todas sus operaciones",
        "KR6",
        REFERENCIA,
        ("        if volume != vela.volume:\n            return None"),
        "",
        (X + "the_turnover_is_the_sum_of_the_trades_that_make_the_candle",),
    ),
    M(
        "el turnover cuenta dos veces una operación repetida",
        "KR6",
        REFERENCIA,
        "    inside = {uid: (p, q) for uid, at, p, q in operaciones if since "
        "<= at < since + 60_000}",
        "    inside = {k: (p, q) for k, (_, at, p, q) in "
        "enumerate(operaciones) if since <= at < since + 60_000}",
        (X + "the_turnover_is_the_sum_of_the_trades_that_make_the_candle",),
    ),
    M(
        "la operación del minuto siguiente",
        "KR6",
        REFERENCIA,
        "if since <= at < since + 60_000}",
        "if since <= at <= since + 60_000}",
        (X + "the_turnover_is_the_sum_of_the_trades_that_make_the_candle",),
    ),
    M(
        "un minuto a medias en la última página",
        "KR6",
        GRABADOR,
        ("            if vela.minuto + MINUTE > whole:\n                break"),
        "",
        (G + "a_minute_cut_by_the_last_page_waits",),
    ),
    M(
        "sin respuesta es una respuesta sin vela",
        "KR6",
        NUCLEO,
        "            if rows is None or len(candles) > 1 or minute in unanswered:",
        "            if rows is None or len(candles) > 1:",
        (G + "a_turnover_that_the_history_does_not_support_is_no_answer",),
    ),
    M(
        "la primera vela abre en su primera operación",
        "KR6",
        TRADUCTOR,
        "                candle = _Vela(minute, price, price, price, price, abierta=False)",
        "                candle = _Vela(minute, price, price, price, price)",
        (Q + "the_first_candle_of_all_waits_for_the_official_close_before_it",),
    ),
    M(
        "un cierre atrasado abre la primera vela",
        "KR6",
        TRADUCTOR,
        "before is None or before[0] < minute - MINUTE)",
        "before is None)",
        (Q + "an_official_close_opens_only_the_minute_after_its_own",),
    ),
    M(
        "un cierre anterior borra el último",
        "KR6",
        TRADUCTOR,
        "            if state.ultima is None or state.ultima[0] < minuto:",
        "            if True:",
        (Q + "an_official_close_known_before_the_first_trade_opens_its_candle",),
    ),
    M(
        "el cierre de otro minuto abre la vela",
        "KR6",
        TRADUCTOR,
        "and not candle.abierta and candle.minuto == minuto + MINUTE:",
        "and not candle.abierta:",
        (Q + "the_first_candle_of_all_waits_for_the_official_close_before_it",),
    ),
    M(
        "nadie pide el cierre que falta",
        "KR6",
        GRABADOR,
        "        for symbol, before in self._corriente.traductor.esperan():",
        "        for symbol, before in []:",
        (G + "after_a_restart_the_first_candle_of_a_contract_opens_at_the_official_close",),
    ),
    M(
        "el cierre se pide sin esperar",
        "KR6",
        GRABADOR,
        "            if not before + MINUTE + STABILIZATION <= now < before + 3 * MINUTE:",
        "            if not now < before + 3 * MINUTE:",
        (G + "after_a_restart_the_first_candle_of_a_contract_opens_at_the_official_close",),
    ),
    M(
        "el contraste cuenta dos veces cada operación",
        "KR6",
        CONTRASTE,
        "    if reglas.lados * volume != vela.volume:",
        "    if 2 * volume != vela.volume:",
        (Q + "a_candle_of_kraken_opens_at_the_close_before_and_counts_each_trade_once",),
    ),
    M(
        "el contraste abre en la primera operación",
        "KR6",
        CONTRASTE,
        "        prices = [vela.anterior, *prices]  # without trades, a flat candle at that price",
        "        pass",
        (
            Q + "a_candle_of_kraken_opens_at_the_close_before_and_counts_each_trade_once",
            Q + "a_quiet_candle_of_kraken_is_flat_at_the_close_before",
        ),
    ),
    M(
        "sin el cierre anterior se contrasta igual",
        "KR6",
        CONTRASTE,
        "    if reglas.abre_en_el_cierre and vela.anterior is None:",
        "    if False:",
        (Q + "without_the_close_before_nothing_is_compared",),
    ),
    M(
        "el contraste de KuCoin mira el cierre anterior",
        "KR11",
        CONTRASTE,
        "    if reglas.abre_en_el_cierre and vela.anterior is not None:",
        "    if vela.anterior is not None:",
        (Q + "a_candle_of_kucoin_is_as_it_was",),
    ),
    M(
        "un salto no quita el S1",
        "KR5",
        NUCLEO,
        "                flow.message(at, valid=False, minute=minute)",
        "                flow.message(at, valid=True, minute=minute)",
        (Q + "only_the_open_minutes_that_a_jump_touches_leave_s1",),
    ),
    M(
        "un salto quita solo el primer minuto",
        "KR5",
        NUCLEO,
        ("            while minute <= last:\n                flow.message(at, valid=False"),
        ("            while minute <= first:\n                flow.message(at, valid=False"),
        (Q + "only_the_open_minutes_that_a_jump_touches_leave_s1",),
    ),
    M(
        "el salto no llega al núcleo",
        "KR5",
        GRABADOR,
        "        self._require_core().on_jump(MARKET, salto.symbol, salto.desde, salto.hasta, at)",
        "        return",
        (G + "a_lost_trade_seen_in_its_minute_takes_it_out_of_s1",),
    ),
    M(
        "el salto se dice después de la operación",
        "KR5",
        GRABADOR,
        (
            "            self._on_jump(salto, at)\n        for message in out.mensajes:\n"
            "            self._on_message(message, at)\n"
        ),
        (
            "            pass\n        for message in out.mensajes:\n"
            "            self._on_message(message, at)\n"
            "        for salto in out.saltos:\n            self._on_jump(salto, at)\n"
        ),
        (J + "a_jump_is_told_before_the_trade_that_shows_it",),
    ),
    M(
        "una vela de mark con 59 segundos",
        "KR7",
        REFERENCIA,
        (
            "    if len(seconds) != 60:\n        return None\n"
            "    ordered = [seconds[k] for k in range(60)]"
        ),
        (
            "    if len(seconds) < 59:\n        return None\n"
            "    ordered = [seconds[k] for k in sorted(seconds)]"
        ),
        (X + "a_mark_needs_its_60_seconds_and_one_value_in_each",),
    ),
    M(
        "dos valores de un segundo",
        "KR7",
        REFERENCIA,
        (
            "        if 0 <= second < 60 and seconds.setdefault(second, value) != value:\n"
            "            return None"
        ),
        ("        if 0 <= second < 60:\n            seconds.setdefault(second, value)"),
        (X + "a_mark_needs_its_60_seconds_and_one_value_in_each",),
    ),
    M(
        "el segundo del minuto siguiente",
        "KR7",
        REFERENCIA,
        "        if 0 <= second < 60 and seconds",
        "        if 0 <= second <= 60 and seconds",
        (X + "a_mark_needs_its_60_seconds_and_one_value_in_each",),
    ),
    M(
        "el canal del mark puede ser S1",
        "KR7",
        MARKS,
        ("        if result.flow_state is not FlowState.S1:\n            return result"),
        "        return result",
        (Q + "the_mark_channel_of_kraken_never_is_s1",),
    ),
    M(
        "un mark que no es un precio prueba su minuto",
        "KR7",
        MARKS,
        (
            "        if mark is None:\n"
            "            slot.anomalies += 1\n"
            "            return\n"
            "        slot.values.setdefault(timestamp // 1000 * 1000, (mark, mark))"
        ),
        (
            "        slot.anomalies += mark is None\n"
            "        slot.values.setdefault(timestamp // 1000 * 1000, (Decimal(1), Decimal(1)))"
        ),
        (Q + "a_mark_that_is_no_price_does_not_prove_its_minute",),
    ),
    M(
        "sin respuesta gasta un intento",
        "KR7",
        GRABADOR,
        "            if not (whole and given is not None):  # no answer yet: it is not an attempt",
        "            if False:",
        (G + "kraken_without_rest_for_an_hour_loses_nothing",),
    ),
    M(
        "el index se escribe sin esperar al mark",
        "KR7",
        GRABADOR,
        (
            "            if mark is not None and index is not None:\n"
            "                candles.append(index)"
        ),
        ("            if index is not None:\n                candles.append(index)"),
        (G + "a_minute_without_a_second_of_its_mark_has_no_mark_and_keeps_its_index",),
    ),
    M(
        "el mark espera al index",
        "KR7",
        GRABADOR,
        ("            if mark is not None:\n                candles.append(mark)"),
        (
            "            if mark is not None and index is not None:\n"
            "                candles.append(mark)"
        ),
        (G + "a_minute_without_its_index_keeps_its_mark_and_says_so",),
    ),
    M(
        "un minuto sin index no se dice",
        "KR7",
        GRABADOR,
        "            await self._db(self.sink.write_exhausted_index, exhausted)",
        "            pass",
        (G + "a_minute_without_its_index_keeps_its_mark_and_says_so",),
    ),
    M(
        "la tasa se escribe antes de los 30 s",
        "KR9",
        GRABADOR,
        ("        if now >= hour + TASA_TRAS:\n            due"),
        ("        if now >= hour:\n            due"),
        (G + "the_rate_of_an_hour_is_written_30_seconds_after_it_begins",),
    ),
    M(
        "la tasa de otra hora",
        "KR9",
        GRABADOR,
        "        current = [t for t in rates if t.desde == hour]",
        "        current = rates",
        (G + "the_rate_of_an_hour_waits_for_the_ticker_that_says_it",),
    ),
    M(
        "la predicción de la hora en curso",
        "KR9",
        GRABADOR,
        "        funding_time=tasa.desde + HORA,",
        "        funding_time=tasa.desde,",
        (G + "the_rate_of_an_hour_is_written_30_seconds_after_it_begins",),
    ),
    M(
        "una hora sin tasa se olvida",
        "KR9",
        GRABADOR,
        "            asked.horas -= set(found)",
        "            asked.horas = set()",
        (G + "the_hours_of_a_stop_come_from_the_history",),
    ),
    M(
        "la historia se pide en cada paso",
        "KR9",
        GRABADOR,
        "            asked.desde = now + HISTORIA_CADA",
        "            pass",
        (G + "the_hours_of_a_stop_come_from_the_history",),
    ),
    M(
        "la historia pasa delante del minuto",
        "KR9",
        GRABADOR,
        "            if self._kraken is None or self._kraken.limitador.room() "
        "< LIBRE_PARA_HISTORIA:",
        "            if self._kraken is None:",
        (G + "the_history_waits_for_the_requests_of_the_minute",),
    ),
    M(
        "tras una reconexión no se mira qué falta",
        "KR9",
        GRABADOR,
        "            self._mirar_historia = True\n",
        "            pass\n",
        (G + "the_hours_without_a_rate_are_looked_for_after_each_reconnection",),
    ),
    M(
        "el día anterior no se compara",
        "KR9",
        GRABADOR,
        "                await self._compara(symbol, asked.dia, given)",
        "                pass",
        (G + "a_rate_kept_with_another_value_is_told_and_never_changed",),
    ),
    M(
        "la tasa absoluta",
        "KR9",
        REFERENCIA,
        '        rate = _finito(row.get("relativeFundingRate"))',
        '        rate = _finito(row.get("fundingRate"))',
        (X + "the_rate_is_the_relative_one_from_its_hour",),
    ),
    M(
        "una tasa a la media hora",
        "KR9",
        REFERENCIA,
        "T[0-9]{2}:00:00(?:",
        "T[0-9]{2}:[0-9]{2}:00(?:",
        (X + "a_rate_that_is_not_of_an_hour_makes_the_answer_useless",),
    ),
    M(
        "dos tasas de una hora",
        "KR9",
        REFERENCIA,
        "        if found.setdefault(hour, rate) != rate:",
        "        if found.setdefault(hour, rate) is None:",
        (X + "two_rates_of_an_hour_make_the_answer_useless",),
    ),
    M(
        "una categoría desconocida entra",
        "KR10",
        REFERENCIA,
        '        and row.get("category") in DE_MONEDA',
        '        and row.get("category") not in DE_OTRA_COSA',
        (X + "only_a_coin_that_trades_in_europe_can_be_in",),
    ),
    M(
        "un contrato de fuera de Europa",
        "KR10",
        REFERENCIA,
        "        and PLATAFORMA in allowed\n",
        "",
        (X + "only_a_coin_that_trades_in_europe_can_be_in",),
    ),
    M(
        "el oro con forma de moneda",
        "KR10",
        REFERENCIA,
        '        and row.get("base") not in FUERA\n',
        "",
        (X + "only_a_coin_that_trades_in_europe_can_be_in",),
    ),
    M(
        "un contrato suspendido",
        "KR10",
        REFERENCIA,
        '    return row.get("tradeable") is True and row.get("suspended") is False',
        '    return row.get("tradeable") is True',
        (X + "only_a_coin_that_trades_in_europe_can_be_in",),
    ),
    M(
        "un libro cruzado en el ticker",
        "KR10",
        REFERENCIA,
        "        if bid < ask:",
        "        if bid <= ask:",
        (X + "a_contract_of_which_nothing_is_known_is_out",),
    ),
    M(
        "la huella de KuCoin cambia",
        "KR11",
        ALIMENTO,
        ('    if row.get("hora_ns", "") is None:\n        del row["hora_ns"]'),
        "",
        (Q + "the_batch_of_a_mark_of_kucoin_has_the_hash_it_had",),
    ),
    M(
        "dos horas de un mark que no son la misma",
        "KR12",
        ALIMENTO,
        "            same = int(self.hora_ns) // 1_000_000 == int(self.kucoin_time)",
        "            same = True",
        (Q + "a_mark_has_one_time_in_two_units",),
    ),
    M(
        "un libro pendiente no sale por tiempo",
        "KR3",
        GRABADOR,
        "            self.pulso(self._clock.now())",
        "            pass",
        (J + "a_book_held_back_goes_out_by_time_without_another_message",),
    ),
    M(
        "tras una desconexión sigue el libro",
        "KR2",
        GRABADOR,
        "            self.traductor.conexion()  # no book is known until the "
        "snapshot of the next one",
        "            pass",
        (J + "after_a_disconnection_no_book_is_known",),
    ),
    M(
        "el grabador no vuelve a pedir un libro roto",
        "KR2",
        GRABADOR,
        "            self._conexion.repite(out.repetir)",
        "            pass",
        (J + "a_broken_book_is_asked_for_again_and_told_as_invalid",),
    ),
    M(
        "media conexión sigue sola",
        "KR3",
        GRABADOR,
        (
            "            if not stop.is_set():\n"
            '                raise RuntimeError("a half of the stream ended by itself")'
        ),
        "",
        (J + "half_a_stream_that_ends_by_itself_ends_it_all",),
    ),
    M(
        "un paso espera sin límite",
        "KR9",
        GRABADOR,
        "        if not starts and (refused or left <= 0):",
        "        if not starts and refused:",
        (G + "what_is_left_of_the_minute_is_the_deadline_of_a_request",),
    ),
    M(
        "lo que queda del minuto se mira y no es el plazo",
        "KR9",
        GRABADOR,
        "            async with asyncio.timeout(None if starts else left):",
        "            async with asyncio.timeout(None):",
        (
            G + "what_is_left_of_the_minute_is_the_deadline_of_a_request",
            G + "a_slow_kraken_never_holds_a_step_for_long",
        ),
    ),
    M(
        "cada petición tiene el tope entero",
        "KR9",
        GRABADOR,
        "            async with asyncio.timeout(None if starts else left):",
        "            async with asyncio.timeout(None if starts else tope):",
        (G + "no_minute_waits_more_than_its_limit",),
    ),
    M(
        "el arranque también tiene plazo",
        "KR9",
        GRABADOR,
        "            async with asyncio.timeout(None if starts else left):",
        "            async with asyncio.timeout(left):",
        (G + "the_start_waits_for_what_it_needs",),
    ),
    M(
        "una petición cortada no se cuenta",
        "KR9",
        GRABADOR,
        """        finally:
            if not starts:
                ended = self._reloj()
                self._esperas.append((ended, ended - now))""",
        """        else:
            if not starts:
                ended = self._reloj()
                self._esperas.append((ended, ended - now))""",
        (G + "what_is_left_of_the_minute_is_the_deadline_of_a_request",),
    ),
    M(
        "una petición cortada para el servicio",
        "KR9",
        GRABADOR,
        "        except (KrakenError, httpx.HTTPError, TimeoutError) as exc:",
        "        except (KrakenError, httpx.HTTPError) as exc:",
        (G + "what_is_left_of_the_minute_is_the_deadline_of_a_request",),
    ),
    M(
        "se pide mientras Kraken descansa",
        "KR9",
        GRABADOR,
        "        refused = not starts and self._kraken.limitador.blocked_until > now",
        "        refused = False",
        (G + "nothing_is_asked_while_kraken_is_left_alone",),
    ),
)


def _corre(pruebas: list[str]) -> tuple[int, list[str]]:
    """How the tests end: pytest's code and the cause of each failure."""
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "informe.xml"
        code = subprocess.run(
            [
                *(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"),
                *(f"--junitxml={report}", f"--basetemp={Path(folder) / 'pruebas'}", *pruebas),
            ],
            cwd=REPO,
            capture_output=True,
            timeout=600,
            # A mutant of the same length, put back within the second, would still run from its
            # bytecode: Python tells one file from the other by its size and its second.
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        ).returncode
        if not report.exists():
            return code, ["no report"]
        root = ET.parse(report).getroot()  # noqa: S314 - our own pytest wrote it
        causes = [
            (node.get("message") or "") if node.tag == "failure" else f"error: {node.tag}"
            for node in root.iter()
            if node.tag in ("failure", "error")
        ]
    return code, causes


def mide(mutante: M) -> tuple[str, str]:
    original = mutante.ruta.read_bytes()
    text = original.decode("utf-8")
    if text.count(mutante.antes) != 1:
        return "NO SE APLICA", f"the text is there {text.count(mutante.antes)} times"
    try:
        mutante.ruta.write_bytes(text.replace(mutante.antes, mutante.despues).encode("utf-8"))
        code, causes = _corre(list(mutante.pruebas))
    finally:
        mutante.ruta.write_bytes(original)
    if code == 0:
        return "ESCAPA", ""
    strange = [c for c in causes if not DE_UNA_PRUEBA.match(c)]
    if code != 1 or not causes or strange:
        return "ERROR", (strange or [f"pytest ended with {code}"])[0]
    return "CAZADO", causes[0]


def _parte(text: str) -> tuple[int, int]:
    i, n = (int(x) for x in text.split("/"))
    if not 1 <= i <= n:
        raise argparse.ArgumentTypeError(f"not a part: {text}")
    return i, n


def main(argv: list[str] | None = None, mutantes: tuple[M, ...] = MUTANTES) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--only", nargs="+", default=[], help="those whose name has this text")
    parser.add_argument("--parte", type=_parte, default=(1, 1), help="i/n: the i-th of n parts")
    args = parser.parse_args(argv)
    chosen = [m for m in mutantes if not args.only or any(o in m.nombre for o in args.only)]
    chosen = chosen[args.parte[0] - 1 :: args.parte[1]]
    if not chosen:
        print("NO SE MIDE  ningún mutante")
        return 2
    named = sorted({p for m in chosen for p in m.pruebas})
    ends = {"CAZADO": 0, "ESCAPA": 0}
    for when in ("al principio", "al final"):
        code, causes = _corre(named)
        if code != 0:
            print(f"NO SE MIDE  sin mutantes, {when}: {causes[:1]}")
            return 2
        if when == "al final":
            break
        for mutante in chosen:
            how, why = mide(mutante)
            cause = why.splitlines()[0][:140] if why else ""
            print(f"{how:<12} {mutante.regla} {mutante.nombre}: {cause}")
            sys.stdout.flush()
            ends[how] = ends.get(how, 0) + 1
    print("RESUMEN  " + ", ".join(f"{how}: {n}" for how, n in ends.items()))
    if set(ends) - {"CAZADO", "ESCAPA"}:
        return 2
    return 1 if ends["ESCAPA"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
