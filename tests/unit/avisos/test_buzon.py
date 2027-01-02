"""The mailbox (``02`` §13.3.2): a notice is a file, with the name of what it tells, and it is
there once."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.avisos.buzon import CARPETAS, NOMBRE, Aviso, AvisoIlegible, Buzon
from kbot.upload.durable import FileOps

from .apoyo import T0, Corte, Pasos, corta_en

textos = st.text(min_size=1, max_size=200).filter(lambda t: t.strip())


def aviso(n: int = 1, at=T0, texto: str | None = None) -> Aviso:
    return Aviso(f"hecho:alerta:{n}", "aviso", at, texto or f"🟡 Ha pasado algo, {n}")


@pytest.fixture
def buzon(tmp_path: Path) -> Buzon:
    for name in (*(f"buzon/{folder}" for folder in CARPETAS), "estado"):
        (tmp_path / name).mkdir(parents=True)
    return Buzon(tmp_path / "buzon", tmp_path / "estado", Pasos())


@settings(max_examples=100, deadline=None, report_multiple_bugs=False)
@given(
    st.text(max_size=80), st.sampled_from(["critica", "aviso", "informativa"]), textos,
    st.timedeltas(timedelta(days=-400), timedelta(days=400)),
)  # fmt: skip
def test_a_notice_comes_back_as_it_was_and_its_name_is_of_what_it_tells(clave, nivel, texto, d):
    one = Aviso(clave, nivel, T0 + d, texto)
    back = Aviso.de(one.datos())
    assert back == one and back.nombre == one.nombre
    assert NOMBRE.fullmatch(one.nombre)
    assert Aviso(clave, "aviso", T0 + d, "otras palabras").nombre == one.nombre
    assert Aviso(clave + "x", nivel, T0 + d, texto).nombre != one.nombre


def test_the_names_are_in_the_order_of_what_happened():
    at = [T0 + timedelta(microseconds=n * 37_000_001) for n in range(50)]
    names = [aviso(n, t).nombre for n, t in enumerate(at)]
    assert names == sorted(names)


@pytest.mark.parametrize(
    "said",
    [
        b"", b"{", b"[]", b"null", b"3", b"\xff\xfe", b"[" * 5000,
        json.dumps({"version": 1}).encode(),
        aviso().datos().replace(b'"version": 1', b'"version": 2'),
        aviso().datos().replace(b'"nivel": "aviso"', b'"nivel": "otro"'),
        aviso().datos().replace(b'"nivel": "aviso"', b'"nivel": ["aviso"]'),
        aviso().datos().replace(b'"version": 1', b'"version": 1, "mas": 1'),
        aviso().datos().replace(b'"at": "2027', b'"at": "hoy'),
        Aviso("x", "aviso", T0, " \n ").datos(),
    ],
)  # fmt: skip
def test_what_is_not_a_notice_is_told_apart(said):
    with pytest.raises(AvisoIlegible):
        Aviso.de(said)


def test_one_that_is_too_big_is_not_read_whole(buzon):
    (buzon.raiz / "pendientes" / aviso().nombre).write_bytes(b" " * (64 * 1024 + 1))
    with pytest.raises(AvisoIlegible, match="grande"):
        buzon.lee(aviso().nombre)


@pytest.mark.parametrize("carpeta", CARPETAS)
def test_one_that_is_in_any_folder_is_not_written_again(buzon, carpeta):
    assert buzon.deja([aviso()]) == 1
    if carpeta != "pendientes":
        buzon.pasa([aviso().nombre], carpeta)
    assert buzon.deja([aviso(texto="con otras palabras")]) == 0
    assert buzon.nombres(carpeta) == [aviso().nombre]
    assert buzon.lee(aviso().nombre, carpeta) == aviso()


def test_it_is_written_apart_and_flushed_before_it_has_its_name(buzon):
    buzon.deja([aviso(1), aviso(2)])
    one = ["write aviso.tmp", "fsync_file aviso.tmp", "rename {}"]
    assert [" ".join(step) for step in buzon.ops.vistos] == [
        *(step.format(aviso(1).nombre) for step in one),
        *(step.format(aviso(2).nombre) for step in one),
        "fsync_directory pendientes",
    ]


def test_the_folder_is_flushed_also_when_everything_was_there(buzon):
    """Who wrote it may have died before doing it."""
    buzon.deja([aviso()])
    buzon.ops.vistos.clear()
    buzon.deja([aviso()])
    assert buzon.ops.vistos == [("fsync_directory", "pendientes")]
    buzon.ops.vistos.clear()
    buzon.deja([])
    assert buzon.ops.vistos == []


def test_moving_flushes_where_they_arrive_before_where_they_leave(buzon):
    """The other way round, a cut of the power could leave a notice in neither folder."""
    buzon.deja([aviso(1), aviso(2)])
    buzon.ops.vistos.clear()
    buzon.pasa([aviso(1).nombre, aviso(2).nombre], "enviados")
    assert buzon.ops.vistos == [
        ("rename", aviso(1).nombre), ("rename", aviso(2).nombre),
        ("fsync_directory", "enviados"), ("fsync_directory", "pendientes"),
    ]  # fmt: skip


@pytest.mark.parametrize("hecho", [False, True])
@pytest.mark.parametrize("step", range(7))
def test_a_cut_while_leaving_them_is_finished_by_doing_it_again(buzon, step, hecho):
    notices = [aviso(1), aviso(2, T0 + timedelta(seconds=1))]
    cut = Buzon(buzon.raiz, buzon.aparte, corta_en(step, hecho))
    with pytest.raises(Corte):
        cut.deja(notices)
    seen = buzon.nombres("pendientes")
    assert all(buzon.lee(name) in notices for name in seen)
    # None of them is half written, nor is there anything else in the folder.
    assert sorted(os.listdir(buzon.raiz / "pendientes")) == sorted(seen)
    buzon.deja(notices)
    assert [buzon.lee(name) for name in buzon.nombres("pendientes")] == notices


def test_what_is_not_a_notice_by_its_name_is_not_looked_at(buzon):
    for name in ("aviso.tmp", "latido.json", ".x.json.tmp", aviso().nombre + "x"):
        (buzon.raiz / "pendientes" / name).write_text("x")
    assert buzon.nombres("pendientes") == [] and not buzon.lleno()


def test_who_only_sends_does_not_leave_any(buzon):
    with pytest.raises(ValueError, match="solo para enviar"):
        Buzon(buzon.raiz).deja([aviso()])


@pytest.mark.skipif(os.name == "nt", reason="Windows does not let anybody make a link")
def test_a_link_in_its_place_is_replaced_and_what_it_points_to_is_not_touched(buzon, tmp_path):
    """Who sends may write in these folders; what it may put there takes the collector nowhere."""
    mine = tmp_path / "estado" / "estado.json"
    mine.write_text("mío")
    for name in (aviso().nombre, "aviso.tmp"):
        (buzon.raiz / "pendientes" / name).symlink_to(mine)
    (buzon.raiz / "pendientes" / aviso(2).nombre).symlink_to(tmp_path / "no existe")
    buzon.deja([aviso(), aviso(2)])
    assert mine.read_text() == "mío"
    assert not (tmp_path / "no existe").exists()
    assert buzon.lee(aviso(2).nombre) == aviso(2)


def test_what_was_told_is_forgotten_after_thirty_days_here_and_what_waits_is_not(buzon):
    """By when it was left here: one of what happened two months ago has just been told."""
    old, fresh = aviso(1, T0 - timedelta(days=60)), aviso(2, T0 - timedelta(days=60))
    waits = aviso(3, T0 - timedelta(days=60))
    buzon.deja([old, fresh, waits])
    buzon.pasa([old.nombre], "enviados")
    buzon.pasa([fresh.nombre], "rechazados")
    for folder, one, days in (("enviados", old, 31), ("rechazados", fresh, 29),
                              ("pendientes", waits, 90)):  # fmt: skip
        when = (T0 - timedelta(days=days)).timestamp()
        os.utime(buzon.raiz / folder / one.nombre, (when, when))
    assert buzon.limpia(T0) == 1
    assert buzon.nombres("enviados") == []
    assert buzon.nombres("rechazados") == [fresh.nombre]
    assert buzon.nombres("pendientes") == [waits.nombre]


def test_the_real_steps_are_those_of_the_other_durable_writes(buzon):
    """Once with the real disk: what is counted above is what is done."""
    Buzon(buzon.raiz, buzon.aparte, FileOps()).deja([aviso()])
    assert buzon.lee(aviso().nombre) == aviso()
