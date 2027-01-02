"""The accounts made again with one order (``02`` §12.9.10, SB11), what is declared by hand, and the
report."""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

import pytest

from kbot.sombra import congelado, rehace
from kbot.sombra.cuenta import CONTEXTO
from kbot.sombra.informe import informe, numero
from kbot.sombra.reglas import RAIZ
from kbot.sombra.sigue import Declarado, a_las
from kbot.sombra.toma import DIARIA
from tests.unit.sombra.apoyo import DIA
from tests.unit.sombra.azar import DE_MARZO, hecha
from tests.unit.sombra.marcha import ARRANQUE, MARZO, VERSION, Marcha

D = Decimal
# It has pairs, an expiry, a doubt and a contract that goes away.
SEMILLA = 415


@pytest.fixture(scope="module")
def mundo(tmp_path_factory) -> Path:
    raiz = tmp_path_factory.mktemp("mundo")
    hecha(raiz, SEMILLA, DE_MARZO)
    return raiz


def lee(carpeta: Path) -> dict[str, bytes]:
    return {x.name: x.read_bytes() for x in carpeta.iterdir()}


# The same files give the same bytes.


def revuelta(origen: Path, destino: Path, r: random.Random) -> Path:
    """The same files, that came in another order, some of them twice, and with a line of the index
    that a crash cut."""
    dias = [*origen.iterdir()]
    r.shuffle(dias)
    for dia in dias:
        (destino / dia.name).mkdir(parents=True)
        suyos = [x for x in dia.iterdir() if x.name != "indice.jsonl"]
        r.shuffle(suyos)
        for x in suyos:
            os.link(x, destino / dia.name / x.name)
        lineas = (dia / "indice.jsonl").read_bytes().splitlines()
        lineas += r.choices(lineas, k=2)
        r.shuffle(lineas)
        rota = lineas[0][: r.randrange(1, len(lineas[0]) - 1)]
        (destino / dia.name / "indice.jsonl").write_bytes(b"\n".join([*lineas, rota]))
    return destino


def test_in_whatever_order_the_files_come(mundo, tmp_path):
    r = random.Random(1)
    cap, dec = (revuelta(mundo / x, tmp_path / x, r) for x in ("cap", "dec"))
    dicho = rehace.declarado(mundo / "raiz" / "config" / "sombra" / "declaraciones.json")
    hecho = rehace.rehace(cap, dec, dicho, VERSION, DE_MARZO[0], hasta(mundo))
    assert rehace.archivos(hecho) == lee(mundo / "sal")


def hasta(mundo: Path) -> Any:
    return rehace.datetime.fromisoformat(json.loads(lee(mundo / "sal")["resumen.json"])["hasta"])


OTRO = """
import sys
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from kbot.sombra import rehace
mundo = Path(sys.argv[1])
dicho = rehace.declarado(mundo / "raiz" / "config" / "sombra" / "declaraciones.json")
hecho = rehace.rehace(mundo / "cap", mundo / "dec", dicho, sys.argv[2],
                      date.fromisoformat(sys.argv[3]), datetime.fromisoformat(sys.argv[4]))
for nombre, cuerpo in sorted(rehace.archivos(hecho).items()):
    print(sha256(cuerpo).hexdigest(), nombre)
"""


def test_another_process_says_the_same(mundo):
    """With other seeds for the sets and dictionaries of Python: nothing comes out in their order.
    And from another folder, with the hour of another place."""
    cuando = (DE_MARZO[0].isoformat(), hasta(mundo).isoformat())
    procesos = [
        subprocess.Popen(
            [sys.executable, "-c", OTRO, str(mundo), VERSION, *cuando],
            env=os.environ | {"PYTHONHASHSEED": semilla, "TZ": "Asia/Tokyo",
                              "PYTHONPATH": str(RAIZ / "src")},
            cwd=mundo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for semilla in ("1", "2")
    ]  # fmt: skip
    dicen = [p.communicate(timeout=240) for p in procesos]
    suyas = [
        f"{hashlib.sha256(x).hexdigest()} {nombre}"
        for nombre, x in sorted(lee(mundo / "sal").items())
    ]
    assert [x.splitlines() for x, _ in dicen] == [suyas, suyas], dicen[0][1][-2000:]


# How far it goes.


@pytest.fixture
def g(tmp_path) -> Marcha:
    g = Marcha(tmp_path / "cap")
    g.monedas()
    g.antes()
    return g


def corre(g: Marcha, hasta: Any = None, dicho: Declarado | None = None) -> rehace.Hecho:
    return rehace.rehace(
        g.m.raiz, g.m.raiz.parent / "dec", dicho or Declarado(), VERSION, g.arranque, hasta
    )


def test_it_goes_as_far_as_the_reader_has_decided(g):
    """The daily toma of Tuesday is here, and what was decided with it is not."""
    martes = ARRANQUE + DIA
    g.horas(ARRANQUE, 0)
    g.diaria(ARRANQUE, {"PF_XBTUSD": "0.1"})
    g.decide(g.m.raiz.parent / "dec")
    g.horas(ARRANQUE, *range(1, 24))
    g.horas(martes, 0, 1)
    g.diaria(martes, {"PF_XBTUSD": "0.2"})
    hecho = corre(g)
    assert hecho.hasta == a_las(martes) + DIARIA
    assert hecho.seguidor.cartera.ultimo.date() == martes  # up to its hourly toma
    assert [x["tocaba"] for x in libro(hecho, "orden")] == [ARRANQUE.isoformat()]
    assert not [x for x in hecho.seguidor.diario if x["que"] == "sin decisión"]


def libro(hecho: rehace.Hecho, que: str) -> list[Any]:
    return [x for x in hecho.seguidor.cartera.libro if x["que"] == que]


def test_without_any_decision_nothing_has_begun(g):
    g.horas(ARRANQUE, 0, 1)
    hecho = corre(g)
    assert hecho.hasta == a_las(ARRANQUE) + DIARIA
    assert [x["que"] for x in hecho.seguidor.cartera.libro] == ["empieza", "valora"]
    cifras = rehace.resumen(hecho)
    assert cifras["concluye"] is None
    assert "todavía no hay conclusión" in informe(con_huellas(cifras))


def con_huellas(cifras: dict[str, Any]) -> dict[str, Any]:
    return cifras | {"huellas": {}}


# What is written by hand.

DICE = {"fuente": "https://www.kraken.com/x", "escrito": "2027-03-27"}
ENTREGA = {"precio": "50010.5"} | DICE
SEXTA = {"desde": "2027-04-05", "que": "Kraken quita los trimestrales"} | DICE


def escrito(ruta: Path, entregas: Any = None, sexta: Any = None, **mas: Any) -> Path:
    dicho = {"entregas": entregas or {}, "parada_6": sexta} | mas
    ruta.write_text(json.dumps(dicho), encoding="utf-8")
    return ruta


def test_what_is_declared_is_read(tmp_path):
    ruta = escrito(tmp_path / "x.json", {"FF_XBTUSD_270326": ENTREGA}, SEXTA)
    assert rehace.declarado(ruta) == Declarado(
        {"FF_XBTUSD_270326": D("50010.5")}, (date(2027, 4, 5), "Kraken quita los trimestrales")
    )
    assert rehace.declarado(escrito(tmp_path / "x.json")) == Declarado()


def test_the_one_of_the_repository_says_nothing_yet():
    assert rehace.declarado() == Declarado()


def sin(x: dict[str, Any], campo: str) -> dict[str, Any]:
    return {k: v for k, v in x.items() if k != campo}


@pytest.mark.parametrize(
    "mal",
    [
        {"entregas": {"PF_XBTUSD": ENTREGA}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"precio": 50010.5}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"precio": "0"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"precio": "-1"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"precio": "nan"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"precio": "50.010,5"}}},
        {"entregas": {"FF_XBTUSD_270326": sin(ENTREGA, "fuente")}},
        {"entregas": {"FF_XBTUSD_270326": sin(ENTREGA, "escrito")}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"fuente": "me lo han dicho"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"fuente": "http://kraken.com/x"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"escrito": "ayer"}}},
        {"entregas": {"FF_XBTUSD_270326": ENTREGA | {"otra": 1}}},
        {"entregas": {"FF_XBTUSD_270326": "50010.5"}},
        {"entregas": ["FF_XBTUSD_270326"]},
        {"sexta": sin(SEXTA, "que")},
        {"sexta": sin(SEXTA, "fuente")},
        {"sexta": SEXTA | {"desde": "5 de abril"}},
        {"sexta": SEXTA | {"precio": "1"}},
        {"sexta": "2027-04-05"},
        {"parada_1": None},
    ],
)
def test_what_is_not_well_written_stops_it(tmp_path, mal):
    with pytest.raises(rehace.NoSeDeclaraAsi):
        rehace.declarado(escrito(tmp_path / "x.json", **mal))


@pytest.mark.parametrize("texto", ["", "{", "[]", "null", '{"entregas": {}}'])
def test_a_file_that_is_not_that_one_stops_it(tmp_path, texto):
    (tmp_path / "x.json").write_text(texto, encoding="utf-8")
    with pytest.raises(rehace.NoSeDeclaraAsi):
        rehace.declarado(tmp_path / "x.json")


@pytest.mark.parametrize(("precio", "dentro"), [(50000, True), (50200, True), (50201, False)])
def test_an_official_delivery_is_used_and_it_is_said_if_it_was_outside(g, precio, dentro):
    """SB8b: the interval of the estimate is not touched, and the account uses that of Kraken."""
    g.horas(ARRANQUE, 0, 1)
    for moneda, suyo in (("XBT", 50000), ("ETH", 2500)):
        g.minutos(moneda, MARZO, suyo, D(suyo) / 250)
    g.horas(MARZO, 7, 8, 9)
    dicho = Declarado({"FF_XBTUSD_270326": D(precio)}, None)
    cifras = rehace.resumen(corre(g, a_las(MARZO, 10), dicho))
    xbt, eth = cifras["entregas"]
    assert (xbt["contrato"], D(xbt["usada"]["centro"]), xbt["dentro"]) == (
        "FF_XBTUSD_270326", precio, dentro,
    )  # fmt: skip
    suya = {k: D(xbt["estimada"][k]) for k in ("menor", "centro", "mayor")}
    assert suya == {"menor": 49800, "centro": 50000, "mayor": 50200}
    assert not eth["usada"]["oficial"] and eth["dentro"]
    dice = informe(con_huellas(cifras))
    assert ("(fuera del intervalo)" in dice) is not dentro


# What the figures say, and the report with them.


def test_the_parts_add_up_to_the_excess(mundo):
    cifras = json.loads(lee(mundo / "sal")["resumen.json"])
    with localcontext(CONTEXTO):
        for x in cifras["cuentas"].values():
            for lado in ("centro", "menor", "mayor"):
                partes = sum(D(p[lado]) for p in x["partidas"].values())
                assert abs(partes - D(x["exceso"][lado])) < D("1e-30")


def test_the_report_says_what_the_figures_do(mundo):
    hay = lee(mundo / "sal")
    cifras, dice = json.loads(hay["resumen.json"]), hay["informe.md"].decode()
    assert informe(cifras) == dice
    (dudosa,) = (x for x in cifras["cuentas"].values() if x["dudas"])
    assert f"{numero(dudosa['valor']['centro'])} (sin cota) USD" in dice
    assert f"no hay cota ({dudosa['dudas'][0]['porque']})" in dice
    for x in cifras["huellas"].values():
        assert x in dice
    for x in cifras["entregas"]:
        assert x["contrato"] in dice
    # What it can never be taken for.
    assert "ni autoriza a usar dinero real" in dice and "Es dinero simulado" in dice


def test_the_files_have_the_fingerprints_that_the_figures_say(mundo):
    hay = lee(mundo / "sal")
    suyas = json.loads(hay["resumen.json"])["huellas"]
    assert suyas == {
        x: hashlib.sha256(hay[x]).hexdigest() for x in hay if x.endswith(".jsonl.gz")
    }  # fmt: skip
    assert len(suyas) == 3


# The command.


def ordena(monkeypatch, *que: str) -> int:
    monkeypatch.setattr(sys, "argv", ["rehace", *que])
    return rehace.main()


def test_without_the_freeze_nothing_is_done(g, tmp_path, monkeypatch, capsys):
    def no_hay() -> Any:
        raise congelado.SinCongelar("el protocolo no está congelado")

    donde = ("--capturas", str(g.m.raiz), "--decisiones", str(tmp_path / "dec"))
    for falla in ("lee", "solo_lo_congelado"):
        with monkeypatch.context() as m:
            m.setattr(congelado, "lee", lambda: congelado.Congelado(VERSION, ARRANQUE))
            m.setattr(congelado, falla, no_hay)
            assert ordena(m, *donde, "--salida", str(tmp_path / "sal")) == 1
        assert "no está congelado" in capsys.readouterr().err
        assert not (tmp_path / "sal").exists()


def test_the_command_writes_what_is_made_and_nothing_over_it(g, tmp_path, monkeypatch, capsys):
    g.horas(ARRANQUE, 0, 1)
    g.diaria(ARRANQUE, {"PF_XBTUSD": "0.1"})
    g.decide(tmp_path / "dec")
    version = congelado.Congelado(VERSION, ARRANQUE)
    monkeypatch.setattr(congelado, "lee", lambda: version)
    miradas = []
    monkeypatch.setattr(congelado, "solo_lo_congelado", lambda: miradas.append(1))
    donde = [
        "--capturas", str(g.m.raiz), "--decisiones", str(tmp_path / "dec"),
        "--salida", str(tmp_path / "salidas" / "una"),
    ]  # fmt: skip
    assert ordena(monkeypatch, *donde) == 0
    assert miradas == [1]
    hay = lee(tmp_path / "salidas" / "una")
    assert hay == rehace.archivos(corre(g))
    dicho = capsys.readouterr().out.splitlines()
    assert sorted(dicho) == sorted(f"{hashlib.sha256(x).hexdigest()}  {n}" for n, x in hay.items())
    with pytest.raises(FileExistsError):
        ordena(monkeypatch, *donde)
    assert lee(tmp_path / "salidas" / "una") == hay


def test_an_instant_without_its_zone_is_refused(monkeypatch, tmp_path, capsys):
    donde = [x for k in ("capturas", "decisiones", "salida") for x in (f"--{k}", str(tmp_path / k))]
    with pytest.raises(SystemExit):
        ordena(monkeypatch, *donde, "--hasta", "2027-03-29T01:00:00")
    assert "necesita su zona" in capsys.readouterr().err
