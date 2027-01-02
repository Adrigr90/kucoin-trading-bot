"""What the reader says and what is understood of it (``02`` §12.9.3, SB3): only the fields that are
allowed come out, and nothing that is not them comes in."""

from __future__ import annotations

import gzip
import json
from datetime import date
from decimal import Decimal

import pytest

from kbot.sombra.decisiones import (
    FUENTE,
    Decisiones,
    Lectura,
    NoSonDecisiones,
    Semana,
    de_los_bytes,
    escribe,
    lee,
)
from tests.unit.sombra import apoyo
from tests.unit.sombra.apoyo import utc

D = Decimal
LUNES, MARTES = date(2027, 1, 18), date(2027, 1, 19)
TOMA, OTRA = "a" * 64, "b" * 64
LECTURA = Lectura("v1", utc(2027, 1, 18, 0, 15), date(2022, 1, 1), date(2027, 1, 17), 143, "c" * 64)
TODO = Decisiones(
    {
        LUNES: (TOMA, {"PF_SOLUSD": D("0.012345678901234567"), "PF_XBTUSD": D(1)}),
        MARTES: (OTRA, {}),
    },
    {LUNES: Semana(TOMA, ("PF_XRPUSD",), ("PF_ADAUSD", "PF_SOLUSD"), D("0.5"), D(0))},
)


def lineas(cuerpo=None):
    return [json.loads(x) for x in (cuerpo or escribe(LECTURA, TODO)).splitlines()]


def bytes_de(filas):
    return b"".join((json.dumps(x) + "\n").encode() for x in filas)


def test_what_is_written_is_read_to_the_last_digit():
    version, suyas = de_los_bytes(escribe(LECTURA, TODO))
    assert (version, suyas) == ("v1", TODO)
    assert str(suyas.dias[LUNES][1]["PF_SOLUSD"]) == "0.012345678901234567"


def test_nothing_else_comes_out():
    """SB3: the list of everything that it can say is here."""
    cabeza, lunes, martes, semana, fin = lineas()
    assert set(cabeza) == {"decide", "version", "cuando", "desde", "hasta", "contratos", "huella"}
    for x in (lunes, martes):
        assert set(x) == {"dia", "toma", "pesos"}
    assert set(semana) == {"lunes", "toma", "compra", "vende", "kA", "kC"}
    assert fin == {"fin": "entera"}
    assert lunes["pesos"] == {"PF_SOLUSD": "0.012345678901234567", "PF_XBTUSD": "1"}


CABEZA, DIA_, SEMANA = 0, 1, 3


@pytest.mark.parametrize(
    ("cual", "cambia"),
    [
        (CABEZA, {"decide": 2}), (CABEZA, {"decide": None}), (CABEZA, {"version": 3}),
        (CABEZA, {"cierres": [1, 2]}), (DIA_, {"precio": "3"}), (SEMANA, {"curva": []}),
        (DIA_, {"dia": "ayer"}), (DIA_, {"dia": 3}), (SEMANA, {"lunes": "2027-02-30"}),
        (DIA_, {"pesos": []}), (DIA_, {"pesos": {"PF_SOLUSD": 0.1}}),
        (DIA_, {"pesos": {"PF_SOLUSD": "1.0001"}}), (DIA_, {"pesos": {"PF_SOLUSD": "-0.1"}}),
        (DIA_, {"pesos": {"PF_SOLUSD": "NaN"}}), (DIA_, {"pesos": {"PF_SOLUSD": "x"}}),
        (DIA_, {"pesos": {"FF_XBTUSD_270326": "0.1"}}), (DIA_, {"pesos": {"cerró a 3": "0.1"}}),
        (SEMANA, {"compra": "PF_SOLUSD"}), (SEMANA, {"vende": [3]}), (SEMANA, {"kA": "2"}),
        (SEMANA, {"kC": 1}), (SEMANA, {"kC": None}),
        # In another order, it would be saying something else of them.
        (SEMANA, {"vende": ["PF_SOLUSD", "PF_ADAUSD"]}),
        (SEMANA, {"vende": ["PF_ADAUSD", "PF_ADAUSD"]}),
        (DIA_, {"pesos": {"PF_XBTUSD": "0.1", "PF_SOLUSD": "0.1"}}),
    ],
)  # fmt: skip
def test_what_is_not_as_it_should_be_is_refused(cual, cambia):
    filas = lineas()
    filas[cual] |= cambia
    with pytest.raises(NoSonDecisiones):
        de_los_bytes(bytes_de(filas))


@pytest.mark.parametrize("cual", range(5))
@pytest.mark.parametrize("campo", ["decide", "version", "toma", "pesos", "compra", "kA", "fin"])
def test_a_field_that_is_missing_is_refused(cual, campo):
    filas = lineas()
    if filas[cual].pop(campo, None) is None:
        return
    with pytest.raises(NoSonDecisiones):
        de_los_bytes(bytes_de(filas))


def test_half_a_file_is_refused():
    entero = escribe(LECTURA, TODO)
    filas = lineas()
    for cuerpo in (bytes_de(filas[:-1]), b"", b"{}\n", entero[:-5], bytes_de([filas[0]])):
        with pytest.raises(NoSonDecisiones):
            de_los_bytes(cuerpo)


def guarda(raiz, suyas, hora=0, version="v1", fuente=FUENTE):
    lectura = Lectura(version, utc(2027, 1, 18, hora), date(2022, 1, 1), LUNES, 143, "c" * 64)
    return apoyo.escribe(raiz, fuente, lectura.cuando, escribe(lectura, suyas))


def test_all_the_runs_together(tmp_path):
    """One run tells Monday; the next one repeats it and tells Tuesday."""
    guarda(tmp_path, Decisiones({LUNES: TODO.dias[LUNES]}, TODO.semanas), 0)
    guarda(tmp_path, TODO, 1)
    guarda(tmp_path, Decisiones(), 2)  # a reading from which nothing new came out
    assert lee(tmp_path, "v1") == TODO
    assert lee(tmp_path / "nada", "v1") == Decisiones()


@pytest.mark.parametrize(
    "cambia",
    [
        Decisiones({LUNES: (OTRA, TODO.dias[LUNES][1])}),
        Decisiones({LUNES: (TOMA, {"PF_SOLUSD": D("0.5")})}),
        Decisiones({}, {LUNES: Semana(TOMA, ("PF_XRPUSD",), (), D("0.5"), D(0))}),
    ],
)
def test_two_runs_that_do_not_say_the_same_stop_it(tmp_path, cambia):
    guarda(tmp_path, TODO, 0)
    guarda(tmp_path, cambia, 1)
    with pytest.raises(NoSonDecisiones, match="dos lecturas"):
        lee(tmp_path, "v1")


def test_what_another_version_said_is_not_looked_at(tmp_path):
    guarda(tmp_path, TODO, 0)
    guarda(tmp_path, Decisiones({LUNES: (OTRA, {})}), 1, version="v0")
    assert lee(tmp_path, "v1") == TODO
    assert lee(tmp_path, "v0").dias == {LUNES: (OTRA, {})}


def test_a_file_that_is_not_what_its_line_says_stops_it(tmp_path):
    linea = guarda(tmp_path, TODO)
    ruta = tmp_path / "2027-01-18" / linea["archivo"]
    ruta.write_bytes(gzip.compress(escribe(LECTURA, Decisiones()), 1, mtime=0))
    with pytest.raises(NoSonDecisiones, match="no es lo que dice su línea"):
        lee(tmp_path, "v1")


def test_other_sources_in_the_folder_are_not_decisions(tmp_path):
    guarda(tmp_path, TODO)
    guarda(tmp_path, Decisiones({LUNES: (OTRA, {})}), 1, fuente="horaria")
    assert lee(tmp_path, "v1") == TODO
