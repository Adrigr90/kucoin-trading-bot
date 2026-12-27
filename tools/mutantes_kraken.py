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
T, F, W, R, C = (
    f"{PRUEBAS}test_{name}.py::test_"
    for name in ("traductor", "traductor_fallos", "ws", "rest", "comprueba_libros")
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
        "una vela sin conocer el cierre anterior",
        "KR6",
        TRADUCTOR,
        "            if before is None or before[0] >= minute:\n                return",
        "            if before is None:\n                before = trade",
        (T + "the_candle_opens_at_the_close_of_the_minute_before",),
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--only", nargs="+", default=[], help="those whose name has this text")
    parser.add_argument("--parte", type=_parte, default=(1, 1), help="i/n: the i-th of n parts")
    args = parser.parse_args(argv)
    chosen = [m for m in MUTANTES if not args.only or any(o in m.nombre for o in args.only)]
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
