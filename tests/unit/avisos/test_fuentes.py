"""What each source says (``02`` §13.3.3): the units of systemd, the disks, and what it means."""

from __future__ import annotations

import itertools
import json
import shutil
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from kbot.avisos import fuentes
from kbot.avisos.fuentes import Disco, Unidad

from .apoyo import GIB, RELOJ, SIEMPRE, T0, TAREA, caida, servidor

# What ``systemctl show --timestamp=unix`` of systemd 255 gives, with the fields that are asked for.
SHOW = """\
Type=notify
RemainAfterExit=no
Result=success
NRestarts=2
ExecMainExitTimestamp=
Id=svc-ingest-kraken.service
Names=svc-ingest-kraken.service
LoadState=loaded
ActiveState=active
SubState=running
UnitFileState=enabled
StateChangeTimestamp=@1767300000
InvocationID=0123456789abcdef0123456789abcdef

Triggers=kbot-backup-kraken.service
Id=kbot-backup-kraken.timer
Names=kbot-backup-kraken.timer
LoadState=loaded
ActiveState=active
SubState=waiting
UnitFileState=enabled
StateChangeTimestamp=@1767300001
InvocationID=1123456789abcdef0123456789abcdef
Result=success

Where=/srv/kbot
Id=srv-kbot.mount
Names=srv-kbot.mount
LoadState=loaded
ActiveState=active
SubState=mounted
UnitFileState=generated
StateChangeTimestamp=@1767200000
InvocationID=2123456789abcdef0123456789abcdef
Result=success
"""
LANZADA = """\
Type=oneshot
RemainAfterExit=no
Result=exit-code
NRestarts=0
ExecMainExitTimestamp=@1767310000
ExecMainStatus=1
Id=kbot-backup-kraken.service
Names=kbot-backup-kraken.service kbot-copia.service
LoadState=loaded
ActiveState=failed
SubState=failed
UnitFileState=static
StateChangeTimestamp=@1767310001
InvocationID=3123456789abcdef0123456789abcdef
"""


class Systemctl:
    """It answers in order, and notes what it was asked."""

    def __init__(self, *answers: str) -> None:
        self.answers, self.asked = list(answers), []

    def __call__(self, *order: str) -> str:
        self.asked.append(order)
        return self.answers.pop(0)


@pytest.fixture
def boot(tmp_path):
    (tmp_path / "boot_id").write_text("6b0e\n", encoding="ascii")
    return tmp_path / "boot_id"


def test_what_systemd_says_is_read_whole(boot):
    listed = (
        "kbot-backup-kraken.timer enabled enabled\nsvc-ingest-kraken.service enabled enabled\n"
        "kbot-netcheck@.service enabled enabled\n\n"
    )
    asked = Systemctl(listed, SHOW, LANZADA)
    seen = fuentes.lee_systemd(asked, boot)
    assert seen.arranque == "6b0e"
    assert [u.nombre for u in seen.unidades] == [
        "kbot-backup-kraken.timer", "srv-kbot.mount", "svc-ingest-kraken.service",
        "kbot-backup-kraken.service",
    ]  # fmt: skip
    (timer, mount, recorder, copy) = seen.unidades
    assert recorder == Unidad(
        nombre="svc-ingest-kraken.service", carga="loaded", archivo="enabled", una_vez=False,
        activo="active", detalle="running", resultado="success", reinicios=2,
        vuelta="0123456789abcdef0123456789abcdef", lanza=(),
        desde=datetime(2026, 1, 1, 20, 40, tzinfo=UTC), acabo_bien=None,
    )  # fmt: skip
    assert timer.lanza == ("kbot-backup-kraken.service",) and not timer.una_vez
    assert copy.una_vez and copy.acabo_bien is None  # it ended, and badly
    assert seen.habilitadas == {timer.nombre, mount.nombre, recorder.nombre}
    assert seen.vigiladas == seen.habilitadas | {copy.nombre}
    # By their names those that are enabled, without the templates; by pattern those in memory.
    (_, names, started) = asked.asked
    assert names[:3] == ("show", "--timestamp=unix", f"--property={','.join(fuentes.CAMPOS)}")
    assert names[3:] == (
        "kbot-backup-kraken.timer", "svc-ingest-kraken.service", *fuentes.PATRONES,
    )  # fmt: skip
    assert started[3:] == ("kbot-backup-kraken.service",)


@pytest.mark.parametrize(
    ("result", "status", "well"),
    [
        ("success", "0", True), ("exit-code", "1", False), ("timeout", "0", False),
        # After «systemctl reset-failed» the result is good again: what its program said stays.
        ("success", "1", False), ("success", "", False),
    ],
)  # fmt: skip
def test_when_it_ended_well_is_only_known_if_it_did(result, status, well):
    said = LANZADA.replace("Result=exit-code", f"Result={result}")
    said = said.replace("ExecMainStatus=1", f"ExecMainStatus={status}")
    ((copy,), _) = fuentes.unidades_de(said)
    at = datetime(2026, 1, 1, 23, 26, 40, tzinfo=UTC)
    assert copy.acabo_bien == (at if well else None)
    ((copy,), _) = fuentes.unidades_de(said.replace("@1767310000", ""))  # it is at work now
    assert copy.acabo_bien is None


def test_what_the_timers_start_is_not_asked_again_if_it_was_there(boot):
    asked = Systemctl("kbot-backup-kraken.timer enabled\n", f"{SHOW}\n{LANZADA}")
    assert len(fuentes.lee_systemd(asked, boot).unidades) == 4
    assert len(asked.asked) == 2


@pytest.mark.parametrize(
    ("answers", "why"),
    [
        (("", ), "ninguna unidad habilitada"),
        (("kbot-x@.service enabled\n",), "ninguna unidad habilitada"),
        (("kbot-otra.service enabled\n", SHOW, LANZADA), "no dice nada de kbot-otra.service"),
        (("srv-kbot.mount enabled\n", SHOW, ""), "no dice nada de kbot-backup-kraken.service"),
    ],
)  # fmt: skip
def test_half_an_answer_is_no_answer(boot, answers, why):
    """One that is missing would be told as right."""
    with pytest.raises(ValueError, match=why):
        fuentes.lee_systemd(Systemctl(*answers), boot)


def test_a_unit_answers_to_any_of_its_names(boot):
    asked = Systemctl("kbot-copia.service enabled\n", f"{SHOW}\n{LANZADA}")
    assert fuentes.lee_systemd(asked, boot)


# -- the table of §13.3.3 --------------------------------------------------------------------------


def segun_la_tabla(u: Unidad, vigilada: bool) -> str:
    """The same as the design says it, row after row."""
    rows = [
        (u.carga != "loaded" and vigilada, "mal"),
        (u.activo == "failed", "mal"),
        (u.detalle in ("auto-restart", "auto-restart-queued"), "mal"),
        (u.activo in ("activating", "deactivating", "reloading", "refreshing", "maintenance"),
         "no se sabe"),
        (u.archivo in ("enabled", "enabled-runtime", "generated") and u.activo == "inactive"
         and not u.una_vez, "mal"),
    ]  # fmt: skip
    return next((said for holds, said in rows if holds), "bien")


def test_when_a_unit_is_wrong_with_every_state_that_there_is():
    told = {"mal": 0, "bien": 0, "no se sabe": 0}
    for load, file, once, active, detail, result, watched in itertools.product(
        ("loaded", "not-found", "bad-setting", "error", "masked"),
        ("enabled", "enabled-runtime", "generated", "static", "disabled", "transient", ""),
        (False, True),
        ("active", "inactive", "failed", "activating", "deactivating", "reloading", "refreshing",
         "maintenance"),
        ("running", "dead", "failed", "exited", "waiting", "mounted", "auto-restart",
         "auto-restart-queued", "start-pre", "stop-sigterm"),
        ("success", "exit-code", "otra"),
        (False, True),
    ):  # fmt: skip
        unit = replace(
            SIEMPRE, carga=load, archivo=file, una_vez=once, activo=active, detalle=detail,
            resultado=result,
        )  # fmt: skip
        why = fuentes.como_esta(unit, watched)
        said = "no se sabe" if why is None else "mal" if why else "bien"
        assert said == segun_la_tabla(unit, watched), unit
        told[said] += 1
    assert min(told.values()) > 1000


@pytest.mark.parametrize(
    ("unit", "level", "first"),
    [
        (SIEMPRE, "critica", "Ha dejado de funcionar: el grabador de precios de Kraken."),
        (replace(SIEMPRE, nombre="srv-kbot.mount"), "critica",
         "Ha dejado de funcionar: el disco de los datos."),
        (replace(SIEMPRE, nombre="postgresql@18-kraken.service"), "critica",
         "Ha dejado de funcionar: la base de datos de Kraken."),
        (TAREA, "aviso", "Ha fallado: la copia de seguridad de Kraken."),
        (RELOJ, "aviso", "Ha fallado: el reloj que lanza la copia de seguridad de Kraken."),
        (replace(SIEMPRE, nombre="kbot-restaurar.path"), "aviso",
         "Ha fallado: lo que espera a la restauración de copias."),
    ],
)  # fmt: skip
@pytest.mark.parametrize("result", [*fuentes.SIGNOS, "algo-nuevo"])
def test_only_what_lives_all_the_time_sounds(unit, level, first, result):
    (bad,) = fuentes.ve_systemd(servidor(caida(unit, T0, result)), {}, T0).malas
    why = fuentes.SIGNOS.get(result, "falló (algo-nuevo)")
    assert (bad.nivel, bad.desde) == (level, T0)
    assert bad.mal.splitlines() == [first, f"Motivo: {why}.", "Qué hacer: díselo a Claude."]


# -- what changes ----------------------------------------------------------------------------------


def hechos(seen: fuentes.Systemd, memory: dict) -> list[str]:
    """What happened, with the memory as the state keeps it from one pass to the next."""
    facts = fuentes.ve_systemd(seen, memory, T0).hechos
    assert json.loads(json.dumps(memory)) == memory
    return [fact.texto.partition("\n")[0] for fact in facts]


def test_a_unit_that_systemd_lifts_by_itself_is_told_each_time():
    memory: dict = {}
    lifted = [replace(SIEMPRE, reinicios=n) for n in (4, 4, 5, 9, 0, 1)]
    told = [hechos(servidor(unit), memory) for unit in lifted]
    line = ["Se ha caído y se ha vuelto a levantar solo: el grabador de precios de Kraken."]
    assert told == [[], [], line, line, [], line]  # the first time nothing is known; by hand, zero


def test_each_lift_has_a_name_of_its_own():
    names = set()
    for life, lifts in itertools.product("ab", range(1, 4)):
        memory = {"reinicios": {SIEMPRE.nombre: 0}}
        unit = replace(SIEMPRE, vuelta=life * 32, reinicios=lifts)
        (fact,) = fuentes.ve_systemd(servidor(unit), memory, T0).hechos
        names.add(fact.clave)
        assert fact.tipo == "reinicio:svc-ingest-kraken.service" and fact.nivel == "aviso"
    assert len(names) == 6


def test_a_server_that_starts_again_is_told_once():
    memory: dict = {}
    told = [hechos(servidor(arranque=boot), memory) for boot in ("b1", "b1", "b2", "b2")]
    assert told == [[], [], ["El servidor se ha reiniciado."], []]


def test_another_set_of_units_is_told_with_what_is_new_and_what_is_missing():
    memory: dict = {}
    other = replace(SIEMPRE, nombre="kbot-nuevo.service")
    hechos(servidor(SIEMPRE, RELOJ), memory)
    (fact,) = fuentes.ve_systemd(servidor(RELOJ, other, TAREA), memory, T0).hechos
    assert fact.texto.splitlines() == [
        "Ha cambiado lo que tiene que estar en marcha en el servidor.",
        "Ya no está: el grabador de precios de Kraken.",
        "Nuevo: «kbot-nuevo service».",
        "Qué hacer: nada, si se acaba de instalar algo. Si no, díselo a Claude.",
    ]
    assert hechos(servidor(RELOJ, other, TAREA), memory) == []


# -- the disks -------------------------------------------------------------------------------------


def test_a_disk_is_over_two_points_below_where_it_began():
    bad: set[str] = set()
    told = []
    for used in (79.9, 80, 78, 77.9, 79.9, 90, 88, 87.9, 78, 77.9):
        seen = fuentes.ve_discos({"/": Disco(used, 9 * GIB), "/srv/kbot": Disco(1, GIB)}, bad)
        bad = {c.clave for c in seen.malas}
        told.append(sorted(key.split(":")[1] for key in bad))
        assert all(c.clave.endswith(":/") and not c.plazo for c in seen.malas)
    one, both = ["aviso"], ["aviso", "critica"]
    assert told == [[], one, one, [], [], both, both, one, one, []]


def test_the_disks_are_read_as_df_does(monkeypatch):
    """What is kept for root counts neither as used nor as free."""
    usage = SimpleNamespace(total=100 * GIB, used=45 * GIB, free=45 * GIB)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage)
    assert fuentes.lee_discos() == dict.fromkeys(("/", "/srv/kbot"), Disco(50.0, 45 * GIB))


def test_the_free_memory(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text("MemTotal:  12000 kB\nMemFree: 1 kB\nMemAvailable:    3072 kB\n")
    assert fuentes.memoria_libre(path) == 3 * 1024**2
    for bad in ("", "MemAvailable: muchos kB\n", "MemTotal: 1 kB\n"):
        path.write_text(bad)
        assert fuentes.memoria_libre(path) is None
    assert fuentes.memoria_libre(tmp_path / "no") is None


# -- the summary, and what does not answer ---------------------------------------------------------


def test_the_summary_of_a_day(tmp_path):
    view, text = fuentes.ve_resumen(tmp_path, date(2027, 1, 1))
    (bad,) = view.malas
    assert text is None and bad.mal.startswith("No está el resumen del simulado del 1/1.")
    (tmp_path / "2027-01-01.txt").write_text("Operaciones: 3", "utf-8")
    view, text = fuentes.ve_resumen(tmp_path, date(2027, 1, 1))
    assert (view.malas, text) == ((), "Operaciones: 3")
    (tmp_path / "2027-01-02.txt").mkdir()
    with pytest.raises(OSError):  # that it cannot be read is not that it is missing
        fuentes.ve_resumen(tmp_path, date(2027, 1, 2))


def test_each_source_says_what_is_not_known_without_it():
    view = fuentes.ve_fuentes(dict.fromkeys(fuentes.QUE, "TimeoutError: 10 s"))
    assert {c.clave for c in view.malas} == {f"fuentes:{name}" for name in fuentes.QUE}
    for bad in view.malas:
        assert (bad.nivel, bad.plazo) == ("critica", timedelta(minutes=3))
        assert "\nDetalle: TimeoutError: 10 s\n" in bad.mal and bad.mal.startswith("No se puede")
