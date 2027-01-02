"""Mutation testing of the notices by Telegram (02 §13.3): it puts back, one at a time, a bug
against a rule AV and checks that the test written for it fails. It works as
``tools.mutantes_kraken``, whose machinery it uses. Without a database: what PostgreSQL does is in
``tests/db/test_avisos_db.py``.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_avisos [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

from tools import mutantes_kraken
from tools.mutantes_kraken import M

ENVIO, TELEGRAM = "src/kbot/avisos/envio.py", "src/kbot/avisos/telegram.py"
TEMAS, RECOGIDA = "src/kbot/avisos/temas.py", "src/kbot/avisos/recogida.py"
BUZON, FUENTES = "src/kbot/avisos/buzon.py", "src/kbot/avisos/fuentes.py"
TEXTOS, EMPAREJA = "src/kbot/avisos/textos.py", "src/kbot/avisos/empareja.py"
E, T, C, R, B, A, F, X, P = (
    f"tests/unit/avisos/test_{name}.py::test_"
    for name in (
        "envio", "telegram", "temas", "recogida", "buzon", "alertas", "fuentes", "textos",
        "empareja",
    )
)  # fmt: skip
MAIN = "tests/unit/avisos/test_main.py::test_"
U = "tests/ci/test_avisos_unidades.py::test_"

MODELO = (C + "it_is_told_when_the_rule_says_and_no_other_time",)
CORTE = (R + "a_cut_at_any_step_gives_the_same_notices_with_the_same_names",)
TARDE = (A + "each_one_is_told_once_however_late_it_ends",)
ESPERA = (E + "too_many_is_waited_for_and_saved",)
NO_CONTESTA = (E + "no_answer_ends_the_pass_and_the_next_one_goes_on",)
LLENO = (R + "with_the_mailbox_full_what_begins_and_ends_is_told_and_the_alerts_wait",)
TABLA = (F + "when_a_unit_is_wrong_with_every_state_that_there_is",)
EN_PUNTO = (P + "the_number_counts_if_it_is_read_before_the_second_600",)

MUTANTES = (
    # --- AV1 and AV2: what was given is what Telegram took, whole
    M(
        "sin respuesta se da por enviado",
        "AV1",
        ENVIO,
        "        if said.aceptado:\n            return True\n",
        "        if said.aceptado or said.nada:\n            return True\n",
        NO_CONTESTA,
    ),
    M(
        "se mueve antes de mandarlo",
        "AV1",
        ENVIO,
        "        if notice is not None and fits and self._manda([notice], ahora):\n"
        "            self._pasa([name], ENVIADOS)\n",
        "        self._pasa([name], ENVIADOS)\n"
        "        if notice is not None and fits and self._manda([notice], ahora):\n",
        NO_CONTESTA,
    ),
    M(
        "un mensaje da por enviados todos los que esperan",
        "AV1",
        ENVIO,
        "                self._pasa([name for name, _ in batch], ENVIADOS)\n"
        "                continue\n",
        "                self._pasa(self.buzon.nombres(PENDIENTES), ENVIADOS)\n"
        "                return\n",
        (E + "a_message_takes_what_fits_to_the_last_character",),
    ),
    M(
        "los que no valen juntos se dan por enviados",
        "AV1",
        ENVIO,
        "        if said.codigo == 400:\n            return False\n",
        "        if said.codigo == 400:\n            return True\n",
        (E + "when_several_are_not_valid_together_they_go_one_by_one",),
    ),
    M(
        "el rechazado se aparta sin decirlo",
        "AV1",
        ENVIO,
        "        self._di(said, level, ahora)\n        self._pasa([name], RECHAZADOS)\n",
        "        self._pasa([name], RECHAZADOS)\n",
        (E + "one_that_is_not_valid_is_named_and_kept_apart",),
    ),
    M(
        "un mensaje lleno hasta el último carácter se parte",
        "AV1",
        ENVIO,
        "            if batch and size > MENSAJE:\n",
        "            if batch and size >= MENSAJE:\n",
        (E + "a_message_takes_what_fits_to_the_last_character",),
    ),
    M(
        "nadie tiene que mirar una clave que no vale",
        "AV1",
        ENVIO,
        'mirar la clave o el chat", bien=False)',
        'mirar la clave o el chat", bien=True)',
        (E + "what_it_does_not_admit_moves_nothing_and_somebody_has_to_look",),
    ),
    M(
        "primero lo más nuevo",
        "AV1",
        BUZON,
        "        return sorted(name for name in found if NOMBRE.fullmatch(name))\n",
        "        return sorted((n for n in found if NOMBRE.fullmatch(n)), reverse=True)\n",
        (E + "what_is_taken_is_moved_and_in_its_order",),
    ),
    M(
        "se escribe otra vez lo que ya se mandó",
        "AV2",
        BUZON,
        "        return any((self.raiz / carpeta / nombre).exists() for carpeta in CARPETAS)\n",
        "        return (self.raiz / PENDIENTES / nombre).exists()\n",
        (B + "one_that_is_in_any_folder_is_not_written_again",),
    ),
    M(
        "al mover, se asegura primero de donde salen",
        "AV1",
        BUZON,
        "        self.ops.fsync_directory(self.raiz / carpeta)\n"
        "        self.ops.fsync_directory(self.raiz / PENDIENTES)\n",
        "        self.ops.fsync_directory(self.raiz / PENDIENTES)\n"
        "        self.ops.fsync_directory(self.raiz / carpeta)\n",
        (B + "moving_flushes_where_they_arrive_before_where_they_leave",),
    ),
    M(
        "se olvida por cuándo pasó y no por cuándo se dejó",
        "AV2",
        BUZON,
        "                if path.stat().st_mtime < limite:\n",
        '                if nombre < f"{ahora - GUARDADOS:%Y%m%dT%H%M%S%f}Z":\n',
        (B + "what_was_told_is_forgotten_after_thirty_days_here_and_what_waits_is_not",),
    ),
    M(
        "se olvida también lo que espera",
        "AV1",
        BUZON,
        "        for carpeta in (ENVIADOS, RECHAZADOS):\n",
        "        for carpeta in CARPETAS:\n",
        (B + "what_was_told_is_forgotten_after_thirty_days_here_and_what_waits_is_not",),
    ),
    # --- AV3: when something is told
    M(
        "se cuenta un instante después del plazo",
        "AV3",
        TEMAS,
        "and lleva >= tema.plazo and",
        "and lleva > tema.plazo and",
        MODELO,
    ),
    M(
        "ya está bien a la primera lectura",
        "AV3",
        TEMAS,
        "    if not tema.mal and tema.dicho and lleva >= SEGUIDAS:\n",
        "    if not tema.mal and tema.dicho:\n",
        MODELO,
    ),
    M(
        "otro mal antes de la media hora",
        "AV3",
        TEMAS,
        "lleva >= tema.plazo and not _calla(tema.ultimo, ahora):\n",
        "lleva >= tema.plazo:\n",
        MODELO,
    ),
    M(
        "un bien de lo que no se contó",
        "AV3",
        TEMAS,
        "    if not tema.mal and tema.dicho and lleva >= SEGUIDAS:\n",
        "    if not tema.mal and lleva >= SEGUIDAS:\n",
        MODELO,
    ),
    M(
        "lo que no se sabe se da por bueno",
        "AV8",
        TEMAS,
        " or clave in malas or clave in vista.inciertas:\n",
        " or clave in malas:\n",
        MODELO,
    ),
    M(
        "las críticas se juntan",
        "AV3",
        TEMAS,
        '            if hecho.nivel == "critica":\n',
        '            if hecho.nivel == "ninguno":\n',
        (C + "every_critical_fact_is_told_at_once",),
    ),
    M(
        "las de un mismo tipo salen una a una",
        "AV3",
        TEMAS,
        "        if _calla(grupo.ultimo, ahora):\n            continue\n",
        "",
        (C + "of_a_kind_the_first_is_told_at_once_and_the_rest_together",),
    ),
    M(
        "un reloj que vuelve atrás deja algo esperando",
        "AV3",
        TEMAS,
        "    _sin_futuro(estado, ahora)\n",
        "",
        (C + "a_clock_that_goes_back_does_not_leave_anything_waiting",),
    ),
    # --- AV4: the key
    M(
        "un fallo de la red dice su texto",
        "AV4",
        TELEGRAM,
        "motivo=type(error).__name__)",
        "motivo=str(error))",
        (T + "a_failure_says_its_class_and_never_the_key",),
    ),
    M(
        "la librería escribe la dirección",
        "AV4",
        TELEGRAM,
        "    calla_la_libreria()\n    return",
        "    return",
        (T + "the_client_that_goes_out_writes_no_address_from_the_first_request",),
    ),
    M(
        "se siguen las redirecciones",
        "AV4",
        TELEGRAM,
        "follow_redirects=False",
        "follow_redirects=True",
        (T + "a_redirection_is_not_followed",),
    ),
    M(
        "se usan los proxies del entorno",
        "AV4",
        TELEGRAM,
        "trust_env=False",
        "trust_env=True",
        (MAIN + "the_proxies_of_the_environment_are_not_used",),
    ),
    M(
        "la clave se ve al imprimir el cliente",
        "AV4",
        TELEGRAM,
        "    clave: str = field(repr=False)\n",
        "    clave: str\n",
        (T + "the_client_does_not_say_its_key_when_it_is_printed",),
    ),
    M(
        "vale otra dirección de fuera",
        "AV4",
        TELEGRAM,
        '    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost"):\n',
        '    if parts.scheme != "http":\n',
        (T + "another_address_is_only_of_this_machine",),
    ),
    M(
        "vale el número de un grupo",
        "AV4",
        EMPAREJA,
        '    alone = chat.get("type") == "private" and who.get("is_bot") is False\n',
        '    alone = who.get("is_bot") is False\n',
        (P + "only_a_private_chat_with_a_person_counts",),
    ),
    M(
        "vale lo que ya había",
        "AV4",
        EMPAREJA,
        "    after = _ultimo(telegram)\n",
        "    after = 0\n",
        (P + "nothing_that_was_there_before_counts",),
    ),
    M(
        "un intento de más",
        "AV4",
        EMPAREJA,
        "            if wrong >= INTENTOS:\n",
        "            if wrong > INTENTOS:\n",
        (P + "at_the_fifth_number_that_is_not_it_stops",),
    ),
    M(
        "se espera al número más de diez minutos",
        "AV4",
        EMPAREJA,
        "ESPERA_S: Final = 600.0 ",
        "ESPERA_S: Final = 900.0 ",
        (P + "it_waits_ten_minutes_and_no_more",),
    ),
    # --- AV14: one pairing, whole and in time
    M(
        "vale un número que se lee tarde",
        "AV14",
        EMPAREJA,
        "            if telegram.reloj() >= ends:\n",
        "            if telegram.reloj() >= ends + 30:\n",
        EN_PUNTO,
    ),
    M(
        "en el segundo 600 todavía vale",
        "AV14",
        EMPAREJA,
        "            if telegram.reloj() >= ends:\n",
        "            if telegram.reloj() > ends:\n",
        EN_PUNTO,
    ),
    M(
        "los diez minutos se miran antes de esperar el turno",
        "AV14",
        EMPAREJA,
        "        telegram.turno()  # the wait for the turn counts too\n"
        "        left = ends - telegram.reloj()\n",
        "        left = ends - telegram.reloj()\n        telegram.turno()\n",
        (P + "nothing_is_asked_nor_waited_for_after_the_ten_minutes",),
    ),
    M(
        "una pregunta espera más allá de los diez minutos",
        "AV14",
        EMPAREJA,
        "plazo=min(left, open_s + PLAZO)",
        "plazo=open_s + PLAZO",
        (P + "nothing_is_asked_nor_waited_for_after_the_ten_minutes",),
    ),
    M(
        "lo que Telegram pide esperar se espera entero",
        "AV14",
        EMPAREJA,
        "telegram.duerme(min(said.espera, max(ends - telegram.reloj(), 0)))",
        "telegram.duerme(said.espera)",
        EN_PUNTO,
    ),
    M(
        "la clave se pone antes que su chat",
        "AV14",
        "deploy/install/15_telegram.sh",
        'printf \'\\n%s\\n\' "$chat" >>"$new"\nsync "$new"\nmv "$new" "$keys/telegram"\n',
        'mv "$new" "$keys/telegram"\nsync "$keys/telegram"\n'
        'printf \'\\n%s\\n\' "$chat" >>"$keys/telegram"\n',
        (MAIN + "wherever_the_key_is_changed_and_cut_what_is_sent_goes_with_one_pair",),
    ),
    M(
        "vale una clave sin su chat",
        "AV14",
        "src/kbot/avisos/__main__.py",
        "    if not CHAT.fullmatch(chat):\n",
        "    if chat and not CHAT.fullmatch(chat):\n",
        (MAIN + "half_of_what_it_needs_sends_nothing",),
    ),
    M(
        "la clave nueva quita la de antes sin haber encontrado su chat",
        "AV14",
        "deploy/install/15_telegram.sh",
        "umask 077 && head -c 200 | tr -d '[:space:]' >\"$new\")\n",
        'umask 077 && head -c 200 | tr -d \'[:space:]\' >"$new")\nmv "$new" "$keys/telegram"\n',
        (U + "the_script_of_the_key_neither_names_it_nor_shows_it",),
    ),
    # --- AV5: the pace
    M(
        "sin esperar entre dos peticiones",
        "AV5",
        TELEGRAM,
        "        self._libre = self.reloj() + RITMO\n",
        "        self._libre = self.reloj()\n",
        (T + "the_pace_is_kept_between_the_end_of_one_and_the_next",),
    ),
    M(
        "once en una pasada",
        "AV5",
        ENVIO,
        "POR_PASADA: Final = 10 ",
        "POR_PASADA: Final = 11 ",
        (E + "ten_requests_at_most_in_a_pass",),
    ),
    M(
        "lo que pide esperar no se guarda",
        "AV5",
        ENVIO,
        "timedelta(seconds=said.espera)\n            self._guarda()\n",
        "timedelta(seconds=said.espera)\n",
        ESPERA,
    ),
    M(
        "la espera se cuenta desde que empezó la pasada",
        "AV5",
        ENVIO,
        "            self.espera = ahora + lasted + timedelta(seconds=said.espera)\n",
        "            self.espera = ahora + timedelta(seconds=said.espera)\n",
        (E + "the_wait_is_counted_from_the_answer",),
    ),
    M(
        "la pasada siguiente no espera",
        "AV5",
        ENVIO,
        "        if self.espera is not None and ahora < self.espera:\n",
        "        if self.espera is not None and ahora > self.espera:\n",
        ESPERA,
    ),
    M(
        "los 35 s se miran antes de esperar el turno",
        "AV5",
        ENVIO,
        "        self.telegram.turno()\n        if self.telegram.reloj()",
        "        if self.telegram.reloj()",
        (E + "the_time_is_looked_at_after_the_wait_for_the_turn",),
    ),
    # --- AV6 and AV9: the words
    M(
        "una alerta desconocida sale sin su nombre",
        "AV6",
        TEXTOS,
        '        que, hacer = f"Alerta del bot: «{limpio(tipo, 80)}».", DILO\n',
        '        que, hacer = "Alerta del bot.", DILO\n',
        (X + "an_alert_that_is_not_known_comes_out_with_its_name",),
    ),
    M(
        "un motivo sin sus palabras",
        "AV6",
        TEXTOS,
        '    "orden_sin_asentar": (',
        '    "orden_sin_asentarse": (',
        (X + "each_alert_has_its_words",),
    ),
    M(
        "las direcciones quedan enteras",
        "AV9",
        TEXTOS,
        '    text = re.sub(r"\\w[\\w+.-]*://\\S*", "(dirección)", text)\n',
        "",
        (X + "what_is_cleaned_stays_clean_and_keeps_the_rest",),
    ),
    M(
        "una dirección de números queda como enlace",
        "AV9",
        TEXTOS,
        '    text = re.sub(r"\\d+(?:\\.\\d+){2,}"',
        '    text = re.sub(r"\\d+(?:\\.\\d+){9,}"',
        (X + "nothing_that_is_told_has_a_link_or_is_too_long",),
    ),
    M(
        "el largo se cuenta en letras y no como Telegram",
        "AV9",
        TEXTOS,
        "    if len(data) <= 2 * largo:\n",
        "    if len(text) <= largo:\n",
        (X + "a_notice_that_does_not_fit_is_cut_and_says_it",),
    ),
    # --- AV7: who has the network does not see the base
    M(
        "la recogida tiene red",
        "AV7",
        "deploy/systemd/kbot-avisos.service",
        "PrivateNetwork=yes\n",
        "PrivateNetwork=no\n",
        (U + "the_one_that_looks_is_isolated_as_the_watchdog_and_has_no_network",),
    ),
    M(
        "el envío ve el socket de la base",
        "AV7",
        "deploy/systemd/kbot-telegram.service",
        "InaccessiblePaths=/srv/kbot -/etc/kbot -/var/run/postgresql\n",
        "InaccessiblePaths=/srv/kbot -/etc/kbot\n",
        (U + "who_has_the_network_does_not_see_the_base_and_who_sees_the_base_has_no_key",),
    ),
    M(
        "el envío puede cambiar una carpeta por un enlace",
        "AV7",
        "deploy/etc/tmpfiles.d/kbot-avisos.conf",
        "d /var/lib/kbot-avisos/buzon 2750 ",
        "d /var/lib/kbot-avisos/buzon 2770 ",
        (U + "the_sender_only_writes_in_the_three_folders",),
    ),
    M(
        "se arranca sin la clave",
        "AV7",
        "deploy/install/14_avisos.sh",
        'if [[ -s "$keys/telegram" ]]; then\n',
        'if [[ -d "$keys" ]]; then\n',
        (U + "the_installation_starts_nothing_without_the_key_and_the_timers_go_last",),
    ),
    # --- AV15: what the report says of the copy
    M(
        "la copia está al día porque la subida acabó bien",
        "AV15",
        RECOGIDA,
        'COPIA: Final = "kbot-vigila-kraken.service"',
        'COPIA: Final = "kbot-upload-kraken.service"',
        (R + "the_end_of_an_upload_is_no_copy",),
    ),
    M(
        "una comprobación de ayer vale hoy",
        "AV15",
        RECOGIDA,
        "        if looked is None or ahora - looked > COPIA_MIRADA:\n",
        "        if looked is None:\n",
        (R + "a_check_that_is_old_or_at_work_says_nothing",),
    ),
    M(
        "acabar mal es acabar",
        "AV15",
        FUENTES,
        "if well else None,\n",
        "if well or True else None,\n",
        (F + "when_it_ended_well_is_only_known_if_it_did",),
    ),
    M(
        "después de «reset-failed» acabó bien",
        "AV15",
        FUENTES,
        ' and said.get("ExecMainStatus") == "0"\n',
        "\n",
        (F + "when_it_ended_well_is_only_known_if_it_did",),
    ),
    # --- AV8: a source that fails
    M(
        "de una fuente que falla todo se da por bueno",
        "AV8",
        RECOGIDA,
        '                self.fallos[name] = f"{type(error).__name__}: {error}"\n',
        '                self.fallos[name] = f"{type(error).__name__}: {error}"\n'
        "                out.append(Vista(name))\n",
        (R + "a_source_that_fails_leaves_the_others_and_what_was_known_of_it",),
    ),
    M(
        "que una fuente falle no se cuenta",
        "AV8",
        RECOGIDA,
        "        return [*out, fuentes.ve_fuentes(self.fallos)]\n",
        "        return out\n",
        (R + "a_source_that_fails_leaves_the_others_and_what_was_known_of_it",),
    ),
    M(
        "media respuesta de systemd vale",
        "AV8",
        FUENTES,
        "    if missing:\n        raise ValueError(",
        "    if missing and not units:\n        raise ValueError(",
        (F + "half_an_answer_is_no_answer",),
    ),
    M(
        "si nadie mira, se dice a la media hora",
        "AV8",
        ENVIO,
        "ATRASO: Final = timedelta(minutes=10)",
        "ATRASO: Final = timedelta(minutes=30)",
        (E + "that_nobody_looks_is_told_and_again_every_six_hours_until_it_is_over",),
    ),
    M(
        "se vuelve a mirar sin que se hubiera dejado",
        "AV8",
        ENVIO,
        "            if self.atraso is not None:\n                self._di(",
        "            if last is not None:\n                self._di(",
        (E + "that_it_looks_again_is_only_told_if_that_it_did_not_was",),
    ),
    # --- AV10 (F7E1-02): which units, and when they are wrong
    M(
        "lo que lanza un reloj no se vigila",
        "AV10",
        FUENTES,
        "        return self.habilitadas | self.lanzadas\n",
        "        return self.habilitadas\n",
        (F + "what_systemd_says_is_read_whole",),
    ),
    M(
        "lo que está arrancando se da por bueno",
        "AV10",
        FUENTES,
        "    if unidad.activo in DE_CAMINO:\n        return None\n",
        '    if unidad.activo in DE_CAMINO:\n        return ""\n',
        TABLA,
    ),
    M(
        "una que se cae y se levanta está bien",
        "AV10",
        FUENTES,
        '        return "se cae y se vuelve a levantar"\n',
        "        return None\n",
        TABLA,
    ),
    M(
        "una tarea que falla suena de noche",
        "AV10",
        FUENTES,
        "    vive = not unidad.una_vez and unidad.nombre",
        "    vive = unidad.nombre",
        (F + "only_what_lives_all_the_time_sounds",),
    ),
    M(
        "un disco se da por vacío en cuanto baja del 80",
        "AV3",
        FUENTES,
        "HOLGURA: Final = 2.0",
        "HOLGURA: Final = 0.0",
        (F + "a_disk_is_over_two_points_below_where_it_began",),
    ),
    # --- AV11: a cut at any step
    M(
        "se deja antes de guardar",
        "AV11",
        RECOGIDA,
        "        self._guarda()\n        new = self.buzon.deja(self.estado.salida)\n",
        "        new = self.buzon.deja(self.estado.salida)\n        self._guarda()\n",
        CORTE,
    ),
    M(
        "lo que dejó un corte no se deja",
        "AV11",
        RECOGIDA,
        "        self.buzon.deja(self.estado.salida)  # what a cut left\n",
        "",
        CORTE,
    ),
    M(
        "lo que hay que dejar no se guarda",
        "AV11",
        TEMAS,
        '        "salida": [json.loads(aviso.datos()) for aviso in estado.salida],\n',
        '        "salida": [],\n',
        CORTE,
    ),
    M(
        "el aviso se escribe ya en su carpeta",
        "AV11",
        BUZON,
        '            aparte = self.aparte / "aviso.tmp"\n',
        '            aparte = carpeta / "aviso.tmp"\n',
        (B + "a_cut_while_leaving_them_is_finished_by_doing_it_again",),
    ),
    M(
        "la carpeta no se asegura si ya estaban",
        "AV11",
        BUZON,
        "            nuevos += 1\n        self.ops.fsync_directory(carpeta)\n",
        "            nuevos += 1\n"
        "        if nuevos:\n            self.ops.fsync_directory(carpeta)\n",
        (B + "the_folder_is_flushed_also_when_everything_was_there",),
    ),
    # --- AV12 (F7E1-01 and F7E1-06): each alert, however late it is confirmed
    M(
        "el suelo sube sin esperar a quien escribía",
        "AV12",
        FUENTES,
        '    if leidas.completa and leidas.escriben.isdisjoint(mark["escriben"]):\n',
        "    if leidas.completa:\n",
        TARDE,
    ),
    M(
        "el suelo sube con la página llena",
        "AV12",
        FUENTES,
        '    if leidas.completa and leidas.escriben.isdisjoint(mark["escriben"]):\n',
        '    if leidas.escriben.isdisjoint(mark["escriben"]):\n',
        (A + "with_a_page_that_is_full_the_floor_waits",),
    ),
    M(
        "el suelo sube hasta lo de ahora y no hasta lo de la marca",
        "AV12",
        FUENTES,
        '        piso, mark = max(piso, mark["hasta"]), None\n',
        "        piso, mark = max(piso, leidas.hasta), None\n",
        TARDE,
    ),
    M(
        "quién escribe se pregunta antes que el número",
        "AV12",
        FUENTES,
        "    hasta = int(_uno(conn, HASTA))\n"
        "    escriben = frozenset(str(name) for (name,) in conn.execute(ESCRIBEN).fetchall())\n",
        "    escriben = frozenset(str(name) for (name,) in conn.execute(ESCRIBEN).fetchall())\n"
        "    hasta = int(_uno(conn, HASTA))\n",
        (A + "who_begins_while_the_pass_asks_is_not_left_below",),
    ),
    M(
        "se empieza por las de ese mismo momento",
        "AV12",
        FUENTES,
        '{"desde": desde - ANTES}',
        '{"desde": desde}',
        (A + "one_that_was_being_written_at_the_first_reading_is_not_left_below",),
    ),
    M(
        "otra base sigue por donde iba la de antes",
        "AV12",
        FUENTES,
        '    if memoria.get("base") == base:\n',
        '    if "base" in memoria:\n',
        (A + "another_base_is_read_from_a_day_back",),
    ),
    M(
        "las que se han leído por encima del suelo no se apuntan",
        "AV12",
        FUENTES,
        '"vistas": sorted(n for n in seen if n > piso),',
        '"vistas": [],',
        TARDE,
    ),
    M(
        "la pasada ve la base como estaba al empezar",
        "AV12",
        FUENTES,
        "psycopg.IsolationLevel.READ_COMMITTED",
        "psycopg.IsolationLevel.REPEATABLE_READ",
        TARDE,
    ),
    # --- AV13: a full mailbox
    M(
        "con el buzón lleno no se mira nada",
        "AV13",
        RECOGIDA,
        "        for name, look in sources.items():\n",
        "        for name, look in () if self.buzon.lleno() else sources.items():\n",
        LLENO,
    ),
    M(
        "con el buzón lleno se siguen leyendo alertas",
        "AV13",
        RECOGIDA,
        "                return None if full else "
        "fuentes.lee_alertas(conn, memory, ahora), blocks\n",
        "                return fuentes.lee_alertas(conn, memory, ahora), blocks\n",
        LLENO,
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
