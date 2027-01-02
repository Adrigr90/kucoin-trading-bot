"""Mutation testing of the portfolio that is followed without money (02 §12.9): it puts back, one
at a time, a bug against a rule SB and checks that the test written for it fails. It works as
``tools.mutantes_kraken``, whose machinery it uses. Without a database, which it never touches.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_sombra [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

from tools import mutantes_kraken
from tools.mutantes_kraken import M

CAPTURA = "src/kbot/sombra/captura.py"
UNIDAD, CADA_HORA = (
    f"deploy/systemd/{name}" for name in ("kbot-sombra@.service", "kbot-sombra-horaria.timer")
)
COPIA = "tools/trae_titulares.py"
C = "tests/unit/sombra/test_captura.py::test_"
U = "tests/ci/test_sombra_unidades.py::test_"

HORARIA = (C + "an_hourly_toma_asks_for_what_the_design_says_and_keeps_every_byte",)
DIARIA = (C + "a_daily_toma_sees_no_book_until_a_minute_after_it_has_all_that_decides",)
RITMO = (C + "there_are_three_questions_a_second_at_most_and_a_toma_ends_in_time",)
NEGATIVA = (C + "a_refusal_ends_the_toma_and_what_there_was_is_kept",)
OTRA_VEZ = (C + "what_fails_is_asked_once_more_after_five_seconds",)
DOS_5XX = (C + "a_second_5xx_ends_the_toma_and_a_second_failure_on_the_way_does_not",)
RARAS = (C + "an_answer_that_is_huge_compressed_or_not_text_is_not_kept",)
SIN_FIN = (C + "an_answer_that_never_ends_costs_its_time_and_no_more",)
CORTE = (C + "wherever_it_dies_a_toma_is_whole_or_it_is_not_there",)
SIN_CUERPO = (C + "a_429_ends_the_toma_whatever_comes_of_its_body",)
TRAS_UN_FALLO = (C + "after_a_failure_the_next_question_waits_too_even_if_it_is_another",)
DE_UNA_EN_UNA = (C + "never_two_tomas_at_once_and_one_after_another_keep_the_pace",)
TRAS_OTRA = (
    C + "what_a_toma_gave_up_does_not_arrive_with_the_next_one",
    C + "nor_does_what_was_given_up_by_one_that_ended_or_was_killed",
    C + "however_a_toma_ends_the_next_one_keeps_the_pace",
)
TRIMESTRE = (C + "what_expires_with_a_quarter",)
ENTREGA = (C + "the_minutes_of_a_delivery_are_the_last_ones_that_are_over",)

MUTANTES = (
    # --- SB5: nothing is decided with what came later
    M(
        "los libros se piden en cuanto están las velas",
        "SB5",
        CAPTURA,
        "        await toma.espera(ESPERA)\n",
        "        pass\n",
        DIARIA,
    ),
    M(
        "cada libro se pide con sus velas",
        "SB5",
        CAPTURA,
        "hoy - timedelta(days=DIAS), None))\n",
        "hoy - timedelta(days=DIAS), None))\n        await toma.pide(libro(simbolo))\n",
        DIARIA,
    ),
    # --- SB4: what is asked
    M(
        "un contrato es trimestral si lo dice su etiqueta",
        "SB4",
        CAPTURA,
        '(es_trimestral(m[0]) or x.get("tag") in LARGOS)',
        'x.get("tag") in LARGOS',
        HORARIA,
    ),
    M(
        "si Kraken mueve una fecha, ese contrato no se pide",
        "SB4",
        CAPTURA,
        '(es_trimestral(m[0]) or x.get("tag") in LARGOS)',
        "es_trimestral(m[0])",
        HORARIA,
    ),
    M(
        "vale cualquier viernes de marzo",
        "SB4",
        CAPTURA,
        "dia.weekday() == 4 and (dia + timedelta(days=7)).month != (dia.month)",
        "dia.weekday() == 4",
        TRIMESTRE,
    ),
    M(
        "vale el último viernes de cualquier mes",
        "SB4",
        CAPTURA,
        "dia.month % 3 == 0 and ",
        "",
        TRIMESTRE,
    ),
    M(
        "un contrato que ya no se negocia no se pide",
        "SB4",
        CAPTURA,
        'if PERPETUO.fullmatch(str(x.get("symbol")))',
        'if x.get("tradeable", True) and PERPETUO.fullmatch(str(x.get("symbol")))',
        DIARIA,
    ),
    M(
        "una clase nueva no se pide",
        "SB4",
        CAPTURA,
        'x.get("category") not in FUERA',
        'x.get("category") not in FUERA | {"Nueva"}',
        DIARIA,
    ),
    M(
        "el nombre de un perpetuo se usa aunque lleve más cosas",
        "SB4",
        CAPTURA,
        "PERPETUO.fullmatch",
        "PERPETUO.match",
        DIARIA,
    ),
    M(
        "el nombre de uno con fecha se usa aunque lleve más cosas",
        "SB4",
        CAPTURA,
        'if (m := CON_FECHA.fullmatch(str(x.get("symbol")))) and m[1] == moneda\n'
        '        and (es_trimestral(m[0]) or x.get("tag") in LARGOS)\n',
        'if (m := CON_FECHA.match(str(x.get("symbol")))) and m[1] == moneda\n'
        '        and (es_trimestral(m[0]) or x.get("tag") in LARGOS)\n',
        HORARIA,
    ),
    M(
        "los minutos de la entrega se piden sin que hayan acabado",
        "SB4",
        CAPTURA,
        "fin + timedelta(seconds=30)",
        "fin",
        ENTREGA,
    ),
    M(
        "el último minuto de la entrega es el de las 08:05",
        "SB4",
        CAPTURA,
        "fin - timedelta(minutes=1)",
        "fin",
        ENTREGA,
    ),
    # --- SB4: how it is asked
    M("cuatro peticiones por segundo", "SB4", CAPTURA, "Final = 0.4\n", "Final = 0.3\n", RITMO),
    M(
        "la espera se cuenta desde que se pidió la anterior (SOMB-11)",
        "SB4",
        CAPTURA,
        "self._siguiente = self.mono() + (OTRA_VEZ if mal else SEPARACION)",
        "self._siguiente += OTRA_VEZ if mal else SEPARACION",
        (*RITMO, C + "a_first_connection_that_is_slow_does_not_bring_the_next_ones_together"),
    ),
    M(
        "una toma pregunta nada más acabar la de antes",
        "SB4",
        CAPTURA,
        "self._siguiente = empieza + OTRA_VEZ",
        "self._siguiente = empieza",
        DE_UNA_EN_UNA,
    ),
    M(
        "una toma solo espera un segundo, como si la de antes hubiera acabado bien (SOMB-12)",
        "SB4",
        CAPTURA,
        "self._siguiente = empieza + OTRA_VEZ",
        "self._siguiente = empieza + 1.0",
        TRAS_OTRA,
    ),
    M(
        "dos tomas preguntan a la vez",
        "SB4",
        CAPTURA,
        "    with una_sola(raiz):\n",
        "    if True:\n",
        DE_UNA_EN_UNA,
    ),
    M(
        "después de un fallo se sigue como si nada",
        "SB4",
        CAPTURA,
        '        mal = "fallo" in linea or codigo >= 500\n',
        "        mal = codigo >= 500\n",
        TRAS_UN_FALLO,
    ),
    M(
        "lo que llegó comprimido y no se leyó no cuenta como fallo",
        "SB4",
        CAPTURA,
        '        mal = "fallo" in linea or codigo >= 500\n',
        "        mal = cortada or codigo >= 500\n",
        TRAS_UN_FALLO,
    ),
    M(
        "la toma no tiene plazo",
        "SB4",
        CAPTURA,
        "        if self.mono() + segundos >= self._hasta:\n",
        "        if segundos < 0:\n",
        SIN_FIN,
    ),
    M(
        "la última respuesta puede pasar del plazo",
        "SB4",
        CAPTURA,
        "min(UNA, self._hasta - self.mono())",
        "UNA",
        RITMO,
    ),
    M(
        "se sigue una redirección",
        "SB4",
        CAPTURA,
        "follow_redirects=False",
        "follow_redirects=True",
        (C + "a_redirection_is_not_followed",),
    ),
    # --- SB4: what fails
    M(
        "un 429 no acaba la toma",
        "SB4",
        CAPTURA,
        "    if codigo == 429:\n        return True\n",
        "",
        NEGATIVA,
    ),
    M(
        "el código solo se sabe si el cuerpo llega entero (SOMB-10)",
        "SB4",
        CAPTURA,
        "                codigo = r.status_code\n"
        '                linea |= {"codigo": codigo, "fecha": r.headers.get("date")}\n'
        "                cuerpo = await _entero(r)\n",
        "                cuerpo = await _entero(r)\n"
        "                codigo = r.status_code\n"
        '                linea |= {"codigo": codigo, "fecha": r.headers.get("date")}\n',
        (*SIN_CUERPO, *DOS_5XX),
    ),
    M(
        "una negativa que llega con un 200 pasa por buena",
        "SB4",
        CAPTURA,
        "    return bool(error) and NEGATIVA",
        "    return codigo != 200 and bool(error) and NEGATIVA",
        NEGATIVA,
    ),
    M(
        "cualquier error que diga Kraken acaba la toma",
        "SB4",
        CAPTURA,
        "    return bool(error) and NEGATIVA.search(json.dumps(error)) is not None\n",
        "    return bool(error)\n",
        (C + "an_error_that_is_not_a_refusal_is_written_and_the_rest_goes_on",),
    ),
    M(
        "lo que falla no se repite",
        "SB4",
        CAPTURA,
        "        if cortada or codigo >= 500:\n",
        "        if codigo >= 500:\n",
        OTRA_VEZ,
    ),
    M(
        "un 5xx no se repite",
        "SB4",
        CAPTURA,
        "        if cortada or codigo >= 500:\n",
        "        if cortada:\n",
        OTRA_VEZ,
    ),
    M(
        "un 5xx se repite enseguida",
        "SB4",
        CAPTURA,
        '        mal = "fallo" in linea or codigo >= 500\n',
        '        mal = "fallo" in linea\n',
        OTRA_VEZ,
    ),
    M(
        "lo que llegó y no vale se pide otra vez",
        "SB4",
        CAPTURA,
        "            cortada = not isinstance(error, ValueError)\n",
        "            cortada = True\n",
        RARAS,
    ),
    M(
        "dos 5xx seguidos no acaban la toma",
        "SB4",
        CAPTURA,
        '                raise Basta("5xx")\n',
        "                return None\n",
        DOS_5XX,
    ),
    M(
        "una respuesta enorme se guarda",
        "SB4",
        CAPTURA,
        "        if len(cuerpo) > TOPE:\n",
        "        if len(cuerpo) > 2 * TOPE:\n",
        RARAS,
    ),
    M(
        "lo comprimido pasa por lo que dice Kraken",
        "SB4",
        CAPTURA,
        '    if r.headers.get("content-encoding", "identity") != "identity":\n'
        '        raise ValueError("respuesta comprimida")\n',
        "",
        RARAS,
    ),
    # --- SB4: what is kept
    M(
        "lo que ha fallado no se apunta",
        "SB4",
        CAPTURA,
        "        self.apunta(linea)\n        if",
        '        if "fallo" not in linea:\n            self.apunta(linea)\n        if',
        DOS_5XX,
    ),
    M(
        "se apunta la hora en que se pidió, y no la que llegó",
        "SB4",
        CAPTURA,
        '            linea["recibida"] = to_rfc3339(self.ahora())\n',
        '            linea["recibida"] = linea["pedida"]\n',
        HORARIA,
    ),
    M(
        "una toma que no acabó no lo dice",
        "SB4",
        CAPTURA,
        "            fin = str(porque)\n",
        "            pass\n",
        NEGATIVA,
    ),
    M(
        "la línea va antes que su archivo",
        "SB4",
        CAPTURA,
        "        archivo = guarda(carpeta, clase, cuerpo, ops)\n",
        '        archivo = f"{clase}_{hashlib.sha256(cuerpo).hexdigest()}.gz"\n'
        '        antes = {"empezada": to_rfc3339(empezada), "archivo": archivo}\n'
        "        anota(carpeta, antes, ops)\n"
        "        guarda(carpeta, clase, cuerpo, ops)\n",
        CORTE,
    ),
    M(
        "con el disco casi lleno se guarda igual",
        "SB4",
        CAPTURA,
        "    if libre(raiz) < LIBRE:\n",
        "    if libre(raiz) < 0:\n",
        (C + "with_the_disk_almost_full_nothing_is_asked",),
    ),
    M(
        "una toma es del día en que acaba",
        "SB4",
        CAPTURA,
        'raiz / f"{empezada:%Y-%m-%d}"',
        "raiz / acabada[:10]",
        (C + "a_toma_is_of_the_day_it_began",),
    ),
    M(
        "una toma sin una sola respuesta buena acaba bien",
        "SB4",
        CAPTURA,
        '    return 0 if linea["buenas"] else 1\n',
        "    return 0\n",
        (C + "it_fails_only_if_nothing_came",),
    ),
    # --- SB4: as it is installed
    M(
        "la unidad ve la base y las claves",
        "SB4",
        UNIDAD,
        "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql\n",
        "",
        (U + "it_is_isolated_as_the_recorder_of_headlines",),
    ),
    M(
        "la unidad llega a la red privada",
        "SB4",
        UNIDAD,
        "169.254.0.0/16 fe80::/10 10.0.0.0/8 ",
        "169.254.0.0/16 fe80::/10 ",
        (U + "it_is_isolated_as_the_recorder_of_headlines",),
    ),
    M(
        "cada toma tiene su usuario y una no puede escribir en la carpeta de la otra",
        "SB4",
        UNIDAD,
        "User=kbot-sombra\n",
        "User=kbot-sombra-%i\n",
        (U + "both_tomas_are_of_the_same_dynamic_user_which_owns_the_folder",),
    ),
    M(
        "una toma perdida se hace más tarde",
        "SB4",
        CADA_HORA,
        "AccuracySec=1s\n",
        "AccuracySec=1s\nPersistent=true\n",
        (U + "each_timer_has_the_hours_of_the_design_and_makes_up_for_none",),
    ),
    M(
        "falta la toma de después de un vencimiento",
        "SB4",
        CADA_HORA,
        "OnCalendar=*-*-* 08:20:40 UTC\n",
        "",
        (U + "each_timer_has_the_hours_of_the_design_and_makes_up_for_none",),
    ),
    M(
        "la copia no trae una toma de más de 4 MB",
        "SB4",
        COPIA,
        "copia(args.destino, por_ssh(args.servidor, raiz), tope)",
        "copia(args.destino, por_ssh(args.servidor, raiz))",
        (
            "tests/unit/test_trae_titulares.py::test_each_copy_looks_in_its_folder_and_has_its_limit",
        ),
    ),
    # --- SB13: apart from the bot
    M(
        "la captura carga la base de datos",
        "SB13",
        CAPTURA,
        "import httpx\nimport structlog\n",
        "import httpx\nimport psycopg  # noqa: F401\nimport structlog\n",
        (U + "it_loads_nothing_of_the_base_of_the_keys_nor_of_the_trade",),
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
