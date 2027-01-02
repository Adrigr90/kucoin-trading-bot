"""One look at everything (``02`` §13.3.3): each source by itself (AV8), a cut at any step (AV11),
a full mailbox (AV13) and the report of the day (AV15)."""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from kbot.avisos import buzon as modulo_buzon
from kbot.avisos import recogida
from kbot.avisos.buzon import Aviso
from kbot.avisos.textos import CABE, SIGUE
from kbot.core import instancia
from kbot.upload import durable, state, vigila

from .apoyo import (
    GIB,
    RELOJ,
    SIEMPRE,
    T0,
    TAREA,
    Corte,
    Mundo,
    caida,
    corta_en,
    discos,
    primeras,
    servidor,
)

LAS_SEIS = datetime(2027, 1, 2, 6, 0, 15, tzinfo=UTC)
ALERTA = {"gravedad": "critica", "motivo": "sin_conjunto"}


@pytest.fixture
def mundo(tmp_path) -> Mundo:
    return Mundo(tmp_path)


def minutos(world: Mundo, n: int) -> None:
    for _ in range(n):
        world.recoge()
        world.reloj.pasa(60)


def dicho(world: Mundo) -> list[str]:
    """The first line of each one that waits."""
    return primeras(world.en("pendientes").values())


def test_when_everything_is_right_nothing_is_told(mundo):
    minutos(mundo, 30)
    assert dicho(mundo) == []
    assert json.loads((mundo.raiz / "buzon" / "latido.json").read_text())["at"].startswith(
        "2027-01-02T02:29:15"
    )


def test_a_unit_that_fails_is_told_in_the_second_reading_and_that_it_is_well_too(mundo):
    mundo.systemd = servidor(caida(SIEMPRE, mundo.reloj.ahora), RELOJ, TAREA)
    minutos(mundo, 1)
    assert dicho(mundo) == []
    minutos(mundo, 1)
    assert dicho(mundo) == ["🔴 Ha dejado de funcionar: el grabador de precios de Kraken."]
    mundo.systemd = servidor()
    minutos(mundo, 2)
    assert dicho(mundo)[1:] == ["🟢 Ya funciona otra vez: el grabador de precios de Kraken."]
    (wrong, _) = mundo.en("pendientes").values()
    assert wrong.splitlines()[1:] == [
        "Motivo: acabó con un error.", "Qué hacer: díselo a Claude.", "",
        "Desde: 03:00 (hora de España)",
    ]  # fmt: skip


# -- AV8 -------------------------------------------------------------------------------------------

FALLOS = [
    OSError("el disco no contesta"), ValueError("systemd no da ninguna unidad habilitada"),
    subprocess.TimeoutExpired("systemctl", 10), subprocess.CalledProcessError(1, "systemctl"),
    psycopg.OperationalError("no hay conexión"), psycopg.errors.QueryCanceled("demasiado"),
    KeyError("Id"), RuntimeError("lo que sea"), RecursionError(), AssertionError(),
]  # fmt: skip


def rompe(world: Mundo, source: str, error: Exception) -> None:
    def fails():
        raise error

    if source == "systemd":
        world.systemd = error
    elif source == "disco":
        world.discos = error
    else:
        world.ojos = replace(world.ojos, conectar=fails)


@pytest.mark.parametrize("error", FALLOS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("source", ["systemd", "disco", "base"])
def test_a_source_that_fails_leaves_the_others_and_what_was_known_of_it(mundo, source, error):
    base = mundo.con_cuenta()
    minutos(mundo, 1)
    # One thing wrong in each source, and told; and then one of the sources stops answering.
    mundo.systemd = servidor(caida(SIEMPRE), RELOJ, TAREA)
    mundo.discos = discos(95)
    base.bloqueos = ("halt_dd",)
    minutos(mundo, 2)
    wrong = dicho(mundo)
    assert len(wrong) == 6  # the service, each disk at 80 % and at 90 %, and the account
    rompe(mundo, source, error)
    minutos(mundo, 3)
    assert dicho(mundo) == wrong
    minutos(mundo, 1)
    broken = sorted({text for text in mundo.deben.values() if _linea(text) not in wrong})
    assert len(broken) == 1
    assert broken[0].startswith("🔴 No se puede") and "Detalle: " in broken[0]
    # The others go on: what they see now is told.
    mundo.systemd = mundo.systemd if source == "systemd" else servidor()
    mundo.discos = mundo.discos if source == "disco" else discos(20)
    base.bloqueos = ()
    minutos(mundo, 3)
    good = [line for line in dicho(mundo) if line.startswith("🟢")]
    said = {
        "systemd": "🟢 Ya funciona otra vez: el grabador de precios de Kraken.",
        "disco": "🟢 Vuelve a haber sitio en el disco de los datos.",
        "base": "🟢 Ya no pasa: El bot ya no abre operaciones: ha perdido demasiado desde su"
        " máximo.",
    }
    for name, line in said.items():
        assert (line in good) == (name != source), f"{name}: {good}"


def _linea(text: str) -> str:
    return text.partition("\n")[0]


@pytest.mark.parametrize("source", ["systemd", "disco", "base"])
def test_a_source_that_hangs_is_one_that_does_not_answer(mundo, monkeypatch, source):
    """The pass has 50 s: each source has its time, and the rest is looked at."""
    monkeypatch.setattr(recogida, "PLAZO_S", 0.05)
    mundo.con_cuenta()
    free = threading.Event()

    def hangs(*_):
        free.wait(20)
        raise OSError("tarde")

    eyes = {"systemd": "systemd", "disco": "discos", "base": "conectar"}
    state = mundo.raiz / "estado"
    every = replace(mundo.ojos, systemd=servidor, discos=discos, memoria=lambda: None)
    one = recogida.Recogida(mundo.buzon, state, replace(every, **{eyes[source]: hangs}))
    one.pasada(T0)
    free.set()
    assert set(one.fallos) == {source} and "TimeoutError" in one.fallos[source]
    assert (mundo.raiz / "buzon" / "latido.json").exists()


def test_a_source_that_answers_again_says_so(mundo):
    mundo.systemd = OSError("no contesta")
    minutos(mundo, 5)
    mundo.systemd = servidor()
    minutos(mundo, 2)
    assert dicho(mundo) == [
        "🔴 No se puede saber si las piezas del bot están en marcha.",
        "🟢 Ya se puede otra vez. Lo que pasaba: No se puede saber si las piezas del bot están en"
        " marcha.",
    ]


# -- AV11 ------------------------------------------------------------------------------------------


def lleno_de_cosas(world: Mundo) -> None:
    """A pass that has to tell of everything there is: conditions that begin and that end, facts,
    alerts, and the report of the day with the summary of the account."""
    base = world.con_cuenta(resumenes=True)
    (world.raiz / "resumen" / "2027-01-01.txt").write_text("Cuenta 1\nOperaciones: 3", "utf-8")
    world.reloj.ahora = LAS_SEIS - timedelta(minutes=2)
    world.systemd = servidor(caida(SIEMPRE), RELOJ, TAREA)
    world.recoge()
    world.reloj.pasa(60)
    world.systemd = servidor(SIEMPRE, RELOJ, caida(TAREA))
    world.recoge()
    world.reloj.pasa(60)
    for n in range(4):
        base.escribe(f"{n}", world.reloj.ahora, dicho=ALERTA)
    base.bloqueos = ("parada_general",)
    world.discos = discos(85)
    again = replace(SIEMPRE, reinicios=3, vuelta="c" * 32)
    world.systemd = servidor(again, RELOJ, caida(TAREA), arranque="b2")


@pytest.mark.parametrize("hecho", [False, True])
def test_a_cut_at_any_step_gives_the_same_notices_with_the_same_names(tmp_path, hecho):
    """And before what was seen is saved, the pass has not been: nothing of it is there."""
    whole = Mundo(tmp_path / "entero")
    lleno_de_cosas(whole)
    before = whole.en("pendientes")
    whole.recoge()
    told = whole.en("pendientes")
    assert len(told) - len(before) > 10
    step, saved = 0, 0
    while True:
        world = Mundo(tmp_path / f"{step}")
        lleno_de_cosas(world)
        state = (world.raiz / "estado" / "estado.json").read_bytes()
        try:
            world.recoge(corta_en(step, hecho))
        except Corte:
            pass
        else:
            break
        left = world.en("pendientes")
        assert left.items() <= told.items()
        if (world.raiz / "estado" / "estado.json").read_bytes() == state:
            assert left == before and saved == 0
        else:
            saved += 1
            # The next pass sees another world, and tells what this one saw as it was.
            world.reloj.pasa(60)
            world.systemd, world.discos = OSError("x"), OSError("x")
            world.ojos = replace(world.ojos, conectar=None, resumenes=None)
            world.recoge()
            assert world.en("pendientes") == told
        step += 1
    assert saved > 3 * (len(told) - len(before))


def test_a_state_that_is_lost_tells_again_what_is_wrong_and_not_the_alerts_it_told(mundo):
    base = mundo.con_cuenta()
    minutos(mundo, 1)
    mundo.systemd = servidor(caida(SIEMPRE), RELOJ, TAREA)
    base.escribe("una", mundo.reloj.ahora, dicho=ALERTA)
    minutos(mundo, 2)
    assert len(dicho(mundo)) == 2
    for lost in (b"{", b"[]", None):
        path = mundo.raiz / "estado" / "estado.json"
        path.unlink() if lost is None else path.write_bytes(lost)
        base.escribe(f"mientras {lost}", mundo.reloj.ahora - timedelta(minutes=1), dicho=ALERTA)
        minutos(mundo, 2)
    lines = dicho(mundo)
    assert sum("grabador" in line for line in lines) == 4
    assert sum("parámetros" in line for line in lines) == 4  # each alert, once


def test_a_state_that_is_lost_when_the_base_does_not_answer_is_still_lost_when_it_does(mundo):
    base = mundo.con_cuenta()
    minutos(mundo, 1)
    base.escribe("una", mundo.reloj.ahora, dicho=ALERTA)
    minutos(mundo, 1)
    (mundo.raiz / "estado" / "estado.json").unlink()
    base.escribe("otra", mundo.reloj.ahora - timedelta(minutes=30), dicho=ALERTA)
    good = mundo.ojos
    rompe(mundo, "base", psycopg.OperationalError("está arrancando"))
    minutos(mundo, 2)
    mundo.ojos = good
    minutos(mundo, 1)
    assert sum("parámetros" in line for line in dicho(mundo)) == 2


# -- AV13 ------------------------------------------------------------------------------------------


def test_with_the_mailbox_full_what_begins_and_ends_is_told_and_the_alerts_wait(mundo):
    """F7E1-04. With the real number, and every pass is the collector started again."""
    base = mundo.con_cuenta()
    minutos(mundo, 1)
    waits = [
        Aviso(f"x:{k}", "aviso", T0 - timedelta(days=1, seconds=-k), f"🟡 espera {k}")
        for k in range(modulo_buzon.LLENO)
    ]
    mundo.buzon.deja(waits)
    base.escribe("una", mundo.reloj.ahora, dicho=ALERTA)
    asked = len(base.preguntas)
    mundo.systemd = servidor(caida(SIEMPRE), RELOJ, TAREA)
    minutos(mundo, 3)
    mundo.systemd = servidor()
    minutos(mundo, 3)
    assert dicho(mundo)[len(waits) :] == [
        "🔴 Ha dejado de funcionar: el grabador de precios de Kraken.",
        "🟢 Ya funciona otra vez: el grabador de precios de Kraken.",
    ]
    assert not any("ops.events" in query for query in base.preguntas[asked:])
    while len(mundo.buzon.nombres("pendientes")) > 2:  # Telegram answers again
        mundo.envia()
        mundo.reloj.pasa(60)
    minutos(mundo, 1)
    mundo.envia()
    arrived = mundo.telegram.avisos()
    assert [text for text in arrived if "espera" in text] == [one.texto for one in waits]
    assert primeras(arrived[len(waits) :]) == [
        "🔴 Ha dejado de funcionar: el grabador de precios de Kraken.",
        "🟢 Ya funciona otra vez: el grabador de precios de Kraken.",
        "🔴 No hay parámetros de riesgo aprobados para usar.",
    ]


# -- once a day ------------------------------------------------------------------------------------


def test_the_report_of_the_day_is_told_once_from_six_on(mundo):
    look = replace(TAREA, nombre=recogida.COPIA, acabo_bien=LAS_SEIS - timedelta(minutes=45))
    mundo.systemd = servidor(caida(SIEMPRE), RELOJ, TAREA, look)
    mundo.reloj.ahora = LAS_SEIS - timedelta(minutes=3)
    for _ in range(3):
        mundo.recoge()
        mundo.envia()
        mundo.reloj.pasa(60)
        mundo.reloj.ahora = mundo.reloj.ahora.replace(second=15, microsecond=0)
    assert len(mundo.telegram.avisos()) == 1
    minutos(mundo, 200)
    (report,) = mundo.en("pendientes").values()
    assert report.splitlines() == [
        "🔵 Parte del 2 ene", "",
        "Piezas vigiladas en el servidor: 3.",
        "Cosas que están mal: 1.",
        "  · Ha dejado de funcionar: el grabador de precios de Kraken.",
        "Avisos del último día ya enviados: 1.",
        "Copia de Kraken en la nube: al día a las 06:15 (hora de España).",
        "Sitio en el disco del sistema: 40,0 GB.",
        "Sitio en el disco de los datos: 40,0 GB.",
        "Memoria libre: 3,0 GB.", "",
        "Si un día no te llega este parte antes de las 9, díselo a Claude.",
    ]  # fmt: skip
    mundo.reloj.ahora = LAS_SEIS + timedelta(days=1)
    minutos(mundo, 1)
    assert [line for line in dicho(mundo) if "Parte" in line] == [
        "🔵 Parte del 2 ene", "🔵 Parte del 3 ene",
    ]  # fmt: skip


SIN_COMPROBAR = "Copia de Kraken en la nube: no se ha podido comprobar que esté al día."


def copia(world: Mundo) -> str:
    """What the report of this day says of the copies."""
    world.recoge()
    (report,) = (text for text in world.en("pendientes").values() if "Parte del" in text)
    return next(line for line in report.splitlines() if "nube" in line)


@pytest.mark.parametrize(
    ("known", "line"),
    [
        # A real upload, and the ones after it end well too but have nothing to send.
        ({"ultima_subida_completa": "2027-01-02T00:10:06+00:00"}, "al día a las 06:15"),
        ({"ultima_subida_completa": "2027-01-01T16:15:00+00:00"}, "al día a las 06:15"),
        ({"ultima_subida_completa": "2027-01-01T16:14:59+00:00"}, "no se ha podido comprobar"),
        # They are put off one after the other.
        ({"ultima_subida_completa": "2027-01-01T12:10:06+00:00",
          "aplazada": {"motivo": "el turno", "hora": "2027-01-02T00:25:00+00:00"}},
         "no se ha podido comprobar"),
        ({"ultima_subida_completa": None}, "no se ha podido comprobar"),  # none yet
        ({"formato": "otro"}, "no se ha podido comprobar"),  # it cannot be read
        (None, "no se ha podido comprobar"),
    ],
)  # fmt: skip
def test_the_end_of_an_upload_is_no_copy(mundo, tmp_path, known, line):
    """F7E1-07. The uploads end well every time; what the report says is what the check of every
    hour saw in the state that they leave."""
    ours, other = (
        replace(instancia.INSTANCES[name], data=tmp_path / name)
        for name in (instancia.KRAKEN, instancia.KUCOIN)
    )
    for who, more in ((ours, known), (other, {})):
        path = who.data / "subidas" / state.STATE
        path.parent.mkdir(parents=True)
        if more is not None:
            durable.write_json(path, state.empty() | {"ocupado": 1} | more)
    checked = LAS_SEIS.replace(hour=5, minute=15, second=0)
    well = not vigila.problems(checked, ours, (other,))
    look = replace(TAREA, nombre="kbot-vigila-kraken.service", acabo_bien=checked if well else None)
    uploads = [
        replace(TAREA, nombre=name, acabo_bien=LAS_SEIS - timedelta(minutes=5))
        for name in ("kbot-upload-kraken.service", "kbot-upload.service")
    ]
    mundo.systemd = servidor(SIEMPRE, look if well else caida(look), *uploads)
    mundo.reloj.ahora = LAS_SEIS
    assert copia(mundo).startswith(f"Copia de Kraken en la nube: {line}")


@pytest.mark.parametrize(
    ("looked", "line"),
    [
        (timedelta(hours=2), "Copia de Kraken en la nube: al día a las 05:00 (hora de España)."),
        (timedelta(hours=2, seconds=1), SIN_COMPROBAR),
        (timedelta(days=1), SIN_COMPROBAR), (None, SIN_COMPROBAR),
    ],
)  # fmt: skip
def test_a_check_that_is_old_or_at_work_says_nothing(mundo, looked, line):
    at = None if looked is None else LAS_SEIS - looked
    mundo.systemd = servidor(SIEMPRE, replace(TAREA, nombre=recogida.COPIA, acabo_bien=at))
    mundo.reloj.ahora = LAS_SEIS
    assert copia(mundo) == line


def test_without_its_check_or_without_systemd_the_copy_is_not_known(mundo):
    mundo.reloj.ahora = LAS_SEIS
    mundo.systemd = servidor()
    assert copia(mundo) == SIN_COMPROBAR
    mundo.systemd, mundo.reloj.ahora = OSError("no"), LAS_SEIS + timedelta(days=1)
    assert mundo.recoge().fallos
    assert all(SIN_COMPROBAR in text for text in mundo.en("pendientes").values() if "Parte" in text)


def test_the_report_comes_also_if_nothing_can_be_looked_at(mundo):
    mundo.reloj.ahora = LAS_SEIS
    mundo.systemd, mundo.discos = OSError("no"), OSError("no")
    minutos(mundo, 1)
    (report,) = mundo.en("pendientes").values()
    assert "Piezas del bot: no se ha podido mirar." in report


def test_with_an_account_the_summary_of_yesterday_goes_after_it(mundo):
    mundo.con_cuenta(resumenes=True)
    mundo.reloj.ahora = LAS_SEIS
    (mundo.raiz / "resumen" / "2027-01-01.txt").write_text(
        "Resumen del 1 de enero\nVer http://x.com/y\n" + "línea larga\n" * 600, "utf-8"
    )
    minutos(mundo, 3)
    report, summary = mundo.en("pendientes").values()
    assert report.startswith("🔵 Parte") and summary.startswith("🔵 El simulado, ayer\n\nResumen")
    assert "http" not in summary and summary.endswith(SIGUE) and len(summary) < CABE


def test_a_summary_that_is_late_is_missed_and_told_when_it_comes(mundo):
    mundo.con_cuenta(resumenes=True)
    mundo.reloj.ahora = LAS_SEIS - timedelta(minutes=2)
    minutos(mundo, 5)
    assert dicho(mundo) == [
        "🔵 Parte del 2 ene", "🟡 No está el resumen del simulado del 1/1.",
    ]  # fmt: skip
    (mundo.raiz / "resumen" / "2027-01-01.txt").write_text("Operaciones: 3", "utf-8")
    minutos(mundo, 5)
    assert sorted(dicho(mundo)[1:]) == [
        "🔵 El simulado, ayer", "🟡 No está el resumen del simulado del 1/1.",
        "🟢 Vuelve a haber resumen diario del simulado.",
    ]  # fmt: skip


def test_the_free_memory_that_cannot_be_read_is_not_in_the_report(mundo):
    mundo.reloj.ahora = LAS_SEIS
    state = mundo.raiz / "estado"
    eyes = recogida.Ojos(systemd=servidor, discos=discos, memoria=lambda: None)
    recogida.Recogida(mundo.buzon, state, eyes).pasada(LAS_SEIS)
    (report,) = mundo.en("pendientes").values()
    assert "Memoria" not in report and f"{GIB}" not in report
