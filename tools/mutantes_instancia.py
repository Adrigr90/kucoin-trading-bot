"""Mutation testing of the second installation (02 §7.11.8 and §7.11.9): it puts back, one at a
time, a bug against a rule KI and checks that the test written for it fails. It works as
``tools.mutantes_kraken``, whose machinery it uses.

Usage, from the repository root (it restores every file it touches; never while another test runs
on the same checkout)::

    python -m tools.mutantes_instancia [--only TEXT ...] [--parte i/n]
"""

from __future__ import annotations

from tools import mutantes_kraken
from tools.mutantes_kraken import M

TURNO, SUBIDA = "src/kbot/upload/turno.py", "src/kbot/upload/service.py"
VIGILA, ALMACEN = "src/kbot/upload/vigila.py", "src/kbot/upload/store.py"
ESTADO, ENTRADAS = "src/kbot/upload/state.py", "src/kbot/restore/inputs.py"
T = "tests/unit/upload/test_turno.py::test_"
MODELO = "tests/unit/upload/test_turno_model.py"
R = "tests/unit/restore/test_inputs.py::test_"
P = "tests/unit/restore/test_steps.py::test_"
C, VALORES = "tests/unit/db/test_conexion.py::test_", "tests/unit/core/test_instancia.py::test_"
DOS = "tests/unit/upload/test_dos_instalaciones.py::test_each_one_keeps_to_its_own"
U, G = "tests/ci/test_unidades_kraken.py::test_", "tests/ci/test_instala_kraken.py::test_"
CONEXION, NOMBRES = "src/kbot/db/conexion.py", "src/kbot/upload/nombres.py"
INSTANCIA, UNIDADES = "src/kbot/core/instancia.py", "deploy/systemd/"
GUION = "deploy/install/11_kraken.sh"
AJENO = "tests/unit/ops/test_cluster_ajeno.py::test_"
PASO = "tests/ci/test_paso9_kraken.py::test_"
CANON = "src/kbot/archive/canonical.py"
TECHO = ("tests/unit/archive/test_canonical.py::test_only_the_copies_take_a_tier_without_ceiling",)
MIRA = "        check_cluster(connection.connection.driver_connection)\n"

MUTANTES = (
    # --- KI4: its part of the hour and the lock
    M(
        "el cerrojo se toma hasta el 50",
        "KI4",
        TURNO,
        "    if now.minute >= CLOSES:\n",
        "    if now.minute >= KILLED:\n",
        (T + "only_the_first_45_minutes_take_the_lock",),
    ),
    M(
        "un envío empieza en el 45",
        "KI4",
        TURNO,
        "if not self.hour <= now < self.hour + timedelta(minutes=CLOSES):",
        "if not self.hour <= now <= self.hour + timedelta(minutes=CLOSES):",
        (T + "no_upload_starts_from_the_45_on",),
    ),
    M(
        "un reintento no mira la hora",
        "KI4",
        ALMACEN,
        "        def put() -> None:\n            if self._before_put is not None:",
        "        def put() -> None:\n            if self._before_put is None:",
        (T + "nor_a_retry",),
    ),
    M(
        "la alarma, a los 55",
        "KI4",
        TURNO,
        "timedelta(minutes=KILLED)\n",
        "timedelta(minutes=55)\n",
        (T + "only_the_first_45_minutes_take_the_lock",),
    ),
    M(
        "sin alarma",
        "KI4",
        TURNO,
        "            alarm((end - now).total_seconds())\n",
        "            pass\n",
        (T + "only_the_first_45_minutes_take_the_lock",),
    ),
    M(
        "con el cerrojo ya no se mira la hora",
        "KI4",
        TURNO,
        "        if _open_hour(now) != hour:\n",
        "        if False:\n",
        (T + "the_hour_is_looked_at_again_with_the_lock",),
    ),
    M(
        "espera al otro más de una hora",
        "KI4",
        TURNO,
        "            if _open_hour(clock()) != hour:\n",
        "            if False:\n",
        (T + "it_waits_for_the_other_one_until_the_45",),
    ),
    M(
        "recién arrancado el servidor",
        "KI4",
        TURNO,
        "    if since_boot() < AFTER_BOOT.total_seconds():\n",
        "    if False:\n",
        (T + "after_a_boot_the_other_one_goes_first",),
    ),
    M(
        "crea el cerrojo que no está",
        "KI4",
        TURNO,
        "os.open(lock, os.O_RDONLY)",
        "os.open(lock, os.O_RDONLY | os.O_CREAT)",
        (T + "a_lock_that_is_not_there_is_an_error_and_is_not_made",),
    ),
    M(
        "abre el cerrojo para escribir",
        "KI4",
        TURNO,
        "os.open(lock, os.O_RDONLY)",
        "os.open(lock, os.O_RDWR)",
        (T + "the_lock_is_opened_to_read_inherited_by_nobody_and_always_closed",),
    ),
    # --- KI4: what the other one may have in the air
    M(
        "la reserva no mira las copias del otro",
        "KI4",
        TURNO,
        "                        waiting += size\n",
        "                        waiting += 0\n",
        (T + "the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole",),
    ),
    M(
        "una copia a medias cuenta como entera",
        "KI4",
        TURNO,
        "if not listed.issuperset(objects_of(path.name, self.other.prefix)):",
        "if listed.isdisjoint(objects_of(path.name, self.other.prefix)):",
        (T + "the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole",),
    ),
    M(
        "busca las copias del otro con el prefijo de esta",
        "KI4",
        TURNO,
        "objects_of(path.name, self.other.prefix)",
        "objects_of(path.name)",
        (T + "the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole",),
    ),
    M(
        "sin las copias globales del otro",
        "KI4",
        TURNO,
        '                (backups / "globales", (local.GLOBALS_PREFIX,)),\n',
        "",
        (T + "the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole",),
    ),
    M(
        "sin cantidad fija",
        "KI4",
        TURNO,
        "return waiting + max(GONE, 2 * hottest)",
        "return waiting",
        (T + "the_reserve_counts_each_copy_of_the_other_one_that_is_not_whole",),
    ),
    M(
        "la cantidad fija no crece",
        "KI4",
        TURNO,
        "return waiting + max(GONE, 2 * hottest)",
        "return waiting + GONE",
        (T + "the_fixed_part_grows_with_the_greatest_hot_copy",),
    ),
    M(
        "si no puede leer la carpeta, no reserva nada",
        "KI4",
        TURNO,
        "        except OSError as error:\n",
        "        except OSError as error:\n            return 0\n",
        (T + "a_directory_that_cannot_be_read_defers",),
    ),
    M(
        "admite sin mirar la reserva",
        "KI4",
        SUBIDA,
        "            if extra and bucket.used + self.reserved + extra > BUDGET_BYTES:\n",
        "            if extra and bucket.used + extra > BUDGET_BYTES:\n",
        (T + "it_admits_over_what_the_other_one_may_have_in_the_air",),
    ),
    M(
        "admite sin mirar la reserva, en el modelo",
        "KI4",
        SUBIDA,
        "            if extra and bucket.used + self.reserved + extra > BUDGET_BYTES:\n",
        "            if extra and bucket.used + extra > BUDGET_BYTES:\n",
        (MODELO,),
    ),
    # --- KI4: one object in the air at most, and noted
    M(
        "lo anota después de enviarlo",
        "KI4",
        SUBIDA,
        '        self.state["en_el_aire"] = note\n        self._save()\n'
        "        with contextlib.suppress(AlreadyExists):\n"
        "            self.store.put_new(namespace, name, path)\n",
        "        with contextlib.suppress(AlreadyExists):\n"
        "            self.store.put_new(namespace, name, path)\n"
        '        self.state["en_el_aire"] = note\n        self._save()\n',
        (T + "each_object_is_noted_durably_before_it_goes_out",),
    ),
    M(
        "lo anota sin escribirlo en el disco",
        "KI4",
        SUBIDA,
        '        self.state["en_el_aire"] = note\n        self._save()\n',
        '        self.state["en_el_aire"] = note\n',
        (T + "each_object_is_noted_durably_before_it_goes_out",),
    ),
    M(
        "con algo en el aire, sube otra cosa",
        "KI4",
        SUBIDA,
        "            wanted = []  # one object in the air at most, and it is still there\n",
        "            pass\n",
        (T + "a_note_whose_copy_is_gone",),
    ),
    M(
        "olvida lo que hay en el aire, en el modelo",
        "KI4",
        SUBIDA,
        "        if self.turn is None or note is None:\n            return True\n",
        "        if self.turn is None or note is None or True:\n"
        '            self.state["en_el_aire"] = None\n            return True\n',
        (MODELO,),
    ),
    M(
        "una copia que ya no está suelta la anotación",
        "KI4",
        SUBIDA,
        "        if copy is None:\n",
        '        if copy is None:\n            self.state["en_el_aire"] = None\n',
        (T + "a_note_whose_copy_is_gone",),
    ),
    M(
        "reenvía sin mirar si cabe",
        "KI4",
        SUBIDA,
        "        if bucket.used + self.reserved + size > BUDGET_BYTES:\n",
        "        if False:\n",
        (T + "what_it_sends_again_has_to_fit_too",),
    ),
    M(
        "da por bueno lo que lee, sea lo que sea",
        "KI4",
        SUBIDA,
        '        if found not in note["huellas"]:\n',
        "        if False:\n",
        (T + "what_is_there_is_not_what_was_sent",),
    ),
    M(
        "una copia rehecha borra la huella de la primera",
        "KI4",
        SUBIDA,
        'sorted({*note["huellas"], sha256})',
        "[sha256]",
        (T + "a_day_copy_made_again_with_what_was_sent_in_the_air",),
    ),
    M(
        "un estado que no se lee se olvida",
        "KI4",
        ESTADO,
        "    if known is None and path.exists():\n",
        "    if False:\n",
        (T + "a_state_that_cannot_be_read_is_not_forgotten",),
    ),
    M(
        "envía un objeto de más de 500 MB",
        "KI4",
        TURNO,
        "            if (size := (copy / name).stat().st_size) > OBJECT_LIMIT:\n",
        "            if (size := (copy / name).stat().st_size) > 10 * OBJECT_LIMIT:\n",
        (T + "an_object_over_the_limit_is_not_sent_nor_its_copy",),
    ),
    # --- F5K1C-08: who says that the bucket is over its budget
    M(
        "el exceso, solo con algo que subir",
        "KI4",
        SUBIDA,
        "            if bucket.used > BUDGET_BYTES:  # also with nothing to upload (F5K1C-08)\n",
        "            if bucket.used > BUDGET_BYTES and copies:\n",
        (T + "the_excess_is_an_error_of_ours_also_with_nothing_to_upload",),
    ),
    M(
        "la comprobación no mira lo que vio el otro",
        "KI4",
        VIGILA,
        "    for who in (*others, ours):\n",
        "    for who in (ours,):\n",
        (T + "the_hourly_check",),
    ),
    M(
        "la comprobación da por bueno un estado que falta",
        "KI4",
        VIGILA,
        '            found.append(f"{who.name}: {path} cannot be read")\n',
        "",
        (T + "the_hourly_check",),
    ),
    M(
        "la comprobación no mira la edad",
        "KI4",
        VIGILA,
        "    if age > oldest:\n",
        "    if False:\n",
        (T + "the_hourly_check",),
    ),
    # --- KI1: whose a copy is
    M(
        "restaura una copia de la otra",
        "KI1",
        ENTRADAS,
        '        if manifest["instancia"] != INSTANCE.name:\n',
        "        if False:\n",
        (R + "a_copy_is_restored_only_where_it_is_from",),
    ),
    M(
        "un manifiesto que no dice nada es de KuCoin",
        "KI1",
        ENTRADAS,
        "    if INSTANCE.name != KUCOIN or not heads or not old:\n",
        "    if INSTANCE.name != KUCOIN or not old and heads:\n",
        (R + "a_copy_is_restored_only_where_it_is_from",),
    ),
    M(
        "una copia antigua vale en Kraken",
        "KI1",
        ENTRADAS,
        "    if INSTANCE.name != KUCOIN or not heads or not old:\n",
        "    if not heads or not old:\n",
        (R + "a_copy_is_restored_only_where_it_is_from",),
    ),
    # --- KI1 and KI2: whose the base is
    M(
        "una base que no dice nada es buena",
        "KI1",
        CONEXION,
        "    if found != exchange:\n",
        "    if found is not None and found != exchange:\n",
        (C + "only_the_base_that_says_its_name_is_opened",),
    ),
    M(
        "una base sin la tabla es buena",
        "KI1",
        CONEXION,
        "    except psycopg.errors.UndefinedTable as error:\n",
        "    except psycopg.errors.UndefinedTable as error:\n        return\n",
        (C + "only_the_base_that_says_its_name_is_opened",),
    ),
    M(
        "del clúster, solo el puerto",
        "KI1",
        CONEXION,
        "    if row != expected:\n",
        "    if row is None or row[0] != expected[0]:\n",
        (C + "before_there_is_a_table_the_cluster_says_it",),
    ),
    M(
        "del clúster, solo la carpeta",
        "KI1",
        CONEXION,
        "    if row != expected:\n",
        "    if row is None or row[1] != expected[1]:\n",
        (C + "before_there_is_a_table_the_cluster_says_it",),
    ),
    M(
        "un destino dado a mano no se mira, en las migraciones",
        "KI1",
        "migrations/env.py",
        MIRA,
        '        if "KBOT_DB_ADMIN_URL" not in os.environ:\n    ' + MIRA,
        (AJENO + "the_cluster_of_another_is_refused_before_anything",),
    ),
    M(
        "un destino dado a mano no se mira, en los roles",
        "KI1",
        "src/kbot/ops/bootstrap.py",
        "        conexion.check_cluster(conn)\n",
        '        if "KBOT_ADMIN_DSN" not in os.environ:\n'
        "            conexion.check_cluster(conn)\n",
        (AJENO + "the_cluster_of_another_is_refused_before_anything",),
    ),
    M(
        "las migraciones van a su clúster, no al que se les da",
        "KI1",
        "migrations/env.py",
        'os.environ.get("KBOT_DB_ADMIN_URL") or INSTANCE.admin_url',
        "INSTANCE.admin_url",
        (AJENO + "its_own_cluster_is_looked_at_and_it_goes_on",),
    ),
    # --- KI7: the copy that the installation makes
    M(
        "la copia pedida espera a su hora",
        "KI7",
        SUBIDA,
        "            if c.name == asked\n            or retention",
        "            if retention",
        (PASO + "the_copy_is_in_the_bucket_at_whatever_hour",),
    ),
    M(
        "pide la copia más vieja",
        "KI7",
        GUION,
        "| sort | tail -n 1)",
        "| sort | head -n 1)",
        (PASO + "repeated_it_wants_the_new_copy_and_not_the_old_one",),
    ),
    M(
        "la pide donde la subida no mira",
        "KI7",
        GUION,
        """/dev/stdin "$own/subidas/pedida" <<<"$newest"\n""",
        """/dev/stdin "$own/subidas/pedida$try" <<<"$newest"\n""",
        (PASO + "a_deferral_takes_it_to_an_hour_without_cadence",),
    ),
    M(
        "una herramienta que abre la base sin mirar",
        "KI1",
        "src/kbot/upload/borrados.py",
        "from kbot.db.conexion import connect\n",
        "from psycopg import connect\n",
        (VALORES + "every_connection_looks_first_at_whose_base_it_is",),
    ),
    M(
        "una carpeta escrita a mano",
        "KI2",
        "src/kbot/archive/retirada.py",
        'ARCHIVE_ROOT = INSTANCE.data / "archive"\n',
        'ARCHIVE_ROOT = Path("/srv/kbot/archive")\n',
        (VALORES + "no_path_and_no_database_is_written_outside_of_here",),
    ),
    M(
        "una instancia vacía es la de KuCoin",
        "KI2",
        INSTANCIA,
        ".get(VARIABLE, KUCOIN))\n",
        ".get(VARIABLE) or KUCOIN)\n",
        (VALORES + "an_unknown_name_stops_the_tool",),
    ),
    M(
        "sin instancia, otro puerto",
        "KI2",
        INSTANCIA,
        "        port=5432,\n",
        "        port=5433,\n",
        (VALORES + "without_a_name_it_is_kucoins_with_the_values_that_are_installed",),
    ),
    # --- KI3: whose an object is
    M(
        "reconoce como suyo un objeto de la otra",
        "KI3",
        NOMBRES,
        "    if not name.startswith(INSTANCE.prefix):\n        return None\n",
        "",
        (DOS,),
    ),
    M(
        "Kraken sube sin su prefijo",
        "KI3",
        NOMBRES,
        "    installation = INSTANCE.prefix if installation is None else installation\n",
        '    installation = "" if installation is None else installation\n',
        (DOS,),
    ),
    # --- KI5: who gets into kbot_kraken
    M(
        "la estrategia entra en la base de Kraken",
        "KI5",
        "src/kbot/db/roles.py",
        'KRAKEN_ROLES: tuple[str, ...] = ("kbot_ingest", ',
        'KRAKEN_ROLES: tuple[str, ...] = ("kbot_strategy", "kbot_ingest", ',
        (VALORES + "kbot_kraken_lets_in_the_five_roles_that_need_it",),
    ),
    # --- KI6: nothing of KuCoin's is touched by the installation
    M(
        "el guion reinicia el grabador de KuCoin",
        "KI6",
        GUION,
        "  systemctl daemon-reload\n  systemd-analyze verify",
        "  systemctl daemon-reload\n  systemctl restart svc-ingest.service\n"
        "  systemd-analyze verify",
        (G + "it_starts_or_stops_nothing_of_kucoins_but_its_two_copies",),
    ),
    M(
        "el guion escribe en una carpeta de KuCoin",
        "KI6",
        GUION,
        '    install -d -o "$owner" -g "$group" -m "$mode" "$own/$directory"\n',
        '    install -d -o "$owner" -g "$group" -m "$mode" "$data/$directory"\n',
        (G + "kucoins_tree_and_directories_are_only_read",),
    ),
    M(
        "el guion borra el clúster para empezar otra vez",
        "KI6",
        GUION,
        '    pg_createcluster "$version"',
        '    pg_dropcluster "$version" "$cluster" || true\n    pg_createcluster "$version"',
        (G + "it_deletes_nothing",),
    ),
    M(
        "el ensayo crea siempre la base de KuCoin",
        "KI1",
        "src/kbot/restore/steps.py",
        "stdin=database_of(roles_text)",
        "stdin=roles_text",
        (P + "each_installation_restores_into_its_own_database",),
    ),
    # --- KI7: it is not installed without a copy that can be restored
    M(
        "una subida aplazada vale como copia",
        "KI7",
        GUION,
        "    sys.exit(3)\n",
        "    sys.exit(0)\n",
        (G + "the_upload_is_waited_for_and_its_deferral_is_not_a_success",),
    ),
    # --- F5K1-13: the copy of a base that has a margin tier without ceiling
    M(
        "el archivo admite un número sin fin",
        "F5K1-13",
        CANON,
        "        if self._endless:\n",
        "        if True:\n",
        TECHO,
    ),
    M(
        "un infinito negativo pasa por el techo",
        "F5K1-13",
        CANON,
        "isinstance(v, Decimal) and v == ENDLESS",
        "isinstance(v, Decimal) and v.is_infinite()",
        TECHO,
    ),
    # --- KI8: a unit is KuCoin's but for the table
    M(
        "la subida de Kraken recupera la hora perdida",
        "KI8",
        UNIDADES + "kbot-upload-kraken.timer",
        "OnCalendar=*-*-* 00/6:05,25:00 UTC\n",
        "OnCalendar=*-*-* 00/6:05,25:00 UTC\nPersistent=true\n",
        (U + "a_unit_of_kraken_is_that_of_kucoin_but_for_the_table",),
    ),
    M(
        "una unidad de Kraken no dice de quién es",
        "KI8",
        UNIDADES + "kbot-backup-kraken.service",
        "Environment=KBOT_INSTANCIA=kraken\n",
        "",
        (U + "a_unit_of_kraken_is_that_of_kucoin_but_for_the_table",),
    ),
    M(
        "el grabador usa la variable de KuCoin para su cerrojo",
        "KI8",
        UNIDADES + "svc-ingest-kraken.service",
        "Environment=KBOT_KRAKEN_REST_LOCK=",
        "Environment=KBOT_REST_LOCK=",
        (U + "a_unit_of_kraken_is_that_of_kucoin_but_for_the_table",),
    ),
)


if __name__ == "__main__":
    raise SystemExit(mutantes_kraken.main(mutantes=MUTANTES))
