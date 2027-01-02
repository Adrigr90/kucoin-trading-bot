"""The reader of the sealed history (``02`` §12.9.3): what it asks for, and only once; that it
decides the same whatever the day the history ends (SB2); and that nothing else comes out (SB3)."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import zlib
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from kbot.sombra import calienta, captura, congelado, cuadra, rehace
from kbot.sombra.calienta import HISTORIA, RESERVA, NoSeLee, Pasado
from kbot.sombra.decisiones import Decisiones, Semana, de_los_bytes, lee
from kbot.sombra.senales import Dia, Panel
from kbot.sombra.sigue import a_las
from kbot.sombra.toma import DIARIA, Respuesta, Toma
from kbot.upload.durable import PersistenceError
from tests.unit.sombra import azar
from tests.unit.sombra.apoyo import API, DIA, VELAS, Mundo, a_las_cero, utc
from tests.unit.sombra.marcha import ARRANQUE, JUNIO, MARZO
from tests.unit.sombra.test_captura import (
    COMPRIMIDO,
    CORTADO,
    SIN_ACABAR,
    Falla,
    Kraken,
    Virtual,
)
from tests.unit.sombra.test_congelado import A_TIEMPO, ETIQUETA, copia, git
from tests.unit.sombra.test_senales import mercado
from tools.congela_sombra import congela

VERSION = congelado.Congelado(ETIQUETA, ARRANQUE)
SABADO = utc(2027, 1, 16, 12, 10)  # two days before the start, and no toma near
PRINCIPIO = ARRANQUE - 200 * DIA


class Secreto:
    """Numbers with so many digits that, wherever one of them is, it has come out."""

    def __init__(self, semilla: int):
        self.r, self.cifras = random.Random(semilla), set[str]()

    def __call__(self, entera: float) -> str:
        cifras = str(self.r.randrange(10**11, 10**12))
        self.cifras.add(cifras)
        return f"{int(entera)}.{cifras}"

    def sale(self, texto: str) -> set[str]:
        hay = (x[i : i + 12] for x in re.findall(r"\d{12,}", texto) for i in range(len(x) - 11))
        return self.cifras.intersection(hay)


class Vida:
    """Fourteen contracts since two hundred days before the start, each one as restless as it is
    called, and their tomas. Of each day only what has happened is known."""

    def __init__(self, raiz: Path, semilla: int = 1, dias: int = 12):
        self.m, self.secreto = Mundo(raiz), Secreto(semilla)
        r = random.Random(semilla)
        self.todas: dict[str, dict[date, tuple[str, str, str]]] = {}
        for i in range(14):
            s, precio = f"PF_{chr(65 + i) * 3}USD", 500.0
            self.m.perpetuo(s, 500)
            suyas = self.todas[s] = {}
            for n in range(200 + dias):
                abre, precio = precio, max(precio * math.exp(r.gauss(0, 0.004 * (i + 1))), 10)
                suyas[PRINCIPIO + n * DIA] = (
                    self.secreto(abre), self.secreto(precio), self.secreto(1000 * (i + 1)),
                )  # fmt: skip
        self.m.perpetuo("PF_EURUSD", 1, category="Forex")
        self.m.perpetuo("PF_NUEVAUSD", 1, category="Una que no existía")
        self.m.perpetuo("PF_PAXGUSD", 4000)

    def el(self, dia: date) -> Mundo:
        for s, suyas in self.todas.items():
            if s in self.m.contratos:
                self.m.velas[s] = {d: v for d, v in suyas.items() if d <= dia}
        return self.m

    def diaria(self, dia: date, **mas: Any) -> dict[str, Any]:
        return self.el(dia).diaria(dia, **mas)


class DelMundo(Kraken):
    """It answers as that world, but for what the test says of an address."""

    def __init__(self, mundo: Mundo, di: Any = None, **mas: Any):
        super().__init__(di, **mas)
        self.mundo = mundo

    async def handle_async_request(self, peticion):
        url = str(peticion.url)
        if url not in self.di:
            codigo, dicho = self.mundo.responde(url)
            self.di[url] = (codigo, json.dumps(dicho, default=str).encode())
        return await super().handle_async_request(peticion)


@pytest.fixture
def c(tmp_path) -> Any:
    """The three folders: the history, the captures and what is decided."""
    suyas = SimpleNamespace(historia=tmp_path / "his", cap=tmp_path / "cap", dec=tmp_path / "dec")
    for carpeta in vars(suyas).values():
        carpeta.mkdir()
    return suyas


@pytest.fixture
def v(c) -> Vida:
    """With a daily toma, which is what the history is compared to."""
    vida = Vida(c.cap)
    vida.diaria(SABADO.date())
    return vida


def baja(c, kraken, t0=SABADO, version=VERSION, **mas) -> tuple[Mapping[str, Any], float]:
    """The download, in virtual time. Returns its reservation, and how long it took."""
    loop = Virtual()

    async def todo():
        async with httpx.AsyncClient(transport=kraken) as cliente:
            opciones = {
                "ahora": lambda: t0 + timedelta(seconds=loop.time()),
                "mono": loop.time,
                "libre": lambda _: 10**12,
            } | mas
            return await calienta.baja(c.historia, c.cap, version, cliente, **opciones)

    try:
        return loop.run_until_complete(todo()), loop.time()
    finally:
        loop.close()


def leida(c) -> dict[str, dict[str, list[str]]]:
    cabeza, *lineas = map(
        json.loads, gzip.decompress((c.historia / HISTORIA).read_bytes()).splitlines()
    )
    assert cabeza == {"historia": 1, "contratos": len(lineas)}
    return {x["contrato"]: {dia: cifras for dia, *cifras in x["velas"]} for x in lineas}


def suyas(vida: Vida, fin: date) -> dict[str, dict[str, list[str]]]:
    """What the history has to have: every candle before a day, with its digits."""
    return {
        s: {d.isoformat(): [*map(str, x)] for d, x in velas.items() if d < fin}
        for s, velas in vida.todas.items()
    }


# The download.


def test_it_asks_once_for_every_contract_and_keeps_what_kraken_wrote(c, v):
    v.m.contratos["PF_BBBUSD"]["tradeable"] = False  # somebody may have it, or it may come back
    v.m.por_pagina = 60
    kraken = DelMundo(v.el(SABADO.date()))
    reserva, tardo = baja(c, kraken)
    assert leida(c) == suyas(v, SABADO.date())
    instruments, *velas = kraken.urls
    assert instruments == f"{API}/instruments"
    hasta = int(a_las_cero(SABADO.date()).timestamp()) - 1
    partes = [re.fullmatch(rf"{VELAS}/trade/(PF_\w+)/1d\?from=(\d+)&to={hasta}", x) for x in velas]
    desde = [
        datetime.fromtimestamp(int(x[2]), UTC).date()
        for x in partes
        if x is not None and x[1] == "PF_AAAUSD"
    ]
    assert desde == [date(2022, 1, 1), *(PRINCIPIO + n * DIA for n in (60, 120, 180))]
    assert len(partes) == 4 * 14 and {x[1] for x in partes if x} == set(v.todas)
    assert kraken.a_su_paso() and tardo < calienta.PLAZO
    assert reserva == json.loads((c.historia / RESERVA).read_bytes())
    cuerpo = (c.historia / HISTORIA).read_bytes()
    assert reserva == {
        "formato": 1, "estado": "completada", "version": ETIQUETA, "intento": 1,
        "empezada": "2027-01-16T12:10:00.000000Z", "acabada": reserva["acabada"],
        "desde": PRINCIPIO.isoformat(), "hasta": "2027-01-15", "contratos": 14,
        "sha256": hashlib.sha256(cuerpo).hexdigest(),
    }  # fmt: skip


def test_what_is_of_the_start_or_later_is_not_asked_for(c, v):
    """It comes from the captures, also if the download was made late."""
    miercoles = SABADO + 4 * DIA
    v.diaria(miercoles.date())
    kraken = DelMundo(v.el(miercoles.date()))
    reserva, _ = baja(c, kraken, t0=miercoles)
    assert reserva["hasta"] == "2027-01-17" and leida(c) == suyas(v, ARRANQUE)
    hasta = int(a_las_cero(ARRANQUE).timestamp()) - 1
    assert all(x.endswith(f"&to={hasta}") for x in kraken.urls[1:])


def test_it_is_not_downloaded_twice(c, v):
    baja(c, DelMundo(v.m))
    antes = {x.name: x.read_bytes() for x in c.historia.iterdir()}
    kraken = DelMundo(v.m)
    with pytest.raises(NoSeLee, match="no se baja otra"):
        baja(c, kraken, t0=SABADO + DIA, version=congelado.Congelado("v9", ARRANQUE))
    assert not kraken.pedidas
    assert {x.name: x.read_bytes() for x in c.historia.iterdir()} == antes


PAGINA = '{"candles": [{"time": 1, "open": "%s"}], "more_candles": %s}'
MALAS: Mapping[str, tuple[Any, str]] = {
    "se niega": ((429, b""), "se_niega"),
    "se niega con un 200": ((200, b'{"error": "apiLimitExceeded"}'), "se_niega"),
    "5xx": ((503, b""), "5xx"),
    "sin conexión": (httpx.ConnectError("x"), "ConnectError"),
    "cortada": ((200, *CORTADO), "ReadError"),
    "sin acabar": ((200, *SIN_ACABAR), "TimeoutError"),
    "comprimida": ((200, *COMPRIMIDO), "ValueError"),
    "no está": ((404, b"{}"), "404"),
    "no es JSON": ((200, b'{"candles": [500.%s'), "200"),
    "un error": ((200, b'{"result": "error", "error": "%s"}'), "200"),
}
SIN_VELAS: Mapping[str, tuple[Any, str]] = {
    "sin velas": ((200, b'{"more_candles": false, "x": "%s"}'), "no son velas"),
    "sin decir si hay más": ((200, b'{"candles": [], "x": "%s"}'), "no son velas"),
    "no dice sí ni no": ((200, (PAGINA % ("%s", '"no"')).encode()), "no son velas"),
    "no avanza": ((200, (PAGINA % ("%s", "true")).encode()), "no avanza"),
    "no avanza, y vacía": ((200, b'{"candles": [], "more_candles": true}'), "no avanza"),
}


@pytest.mark.parametrize("cual", [*MALAS, *SIN_VELAS])
def test_a_try_that_fails_leaves_nothing_and_can_be_made_again(c, v, cual):
    """Whatever fails, and wherever. What is said of it is the contract and the kind of failure."""
    buenas = DelMundo(v.m)
    fijo = utc(2027, 1, 16)
    urls = [f"{API}/instruments"] + [
        f"{VELAS}/trade/{s}/1d?from=1640995200&to={int(fijo.timestamp()) - 1}"
        for s in sorted(v.todas)
    ]
    respuesta, fallo = (MALAS | SIN_VELAS)[cual]
    if isinstance(respuesta, tuple) and isinstance(respuesta[1], bytes):
        cifras = v.secreto(500).encode()
        respuesta = (respuesta[0], respuesta[1].replace(b"%s", cifras), *respuesta[2:])
    donde = [x for x in (0, 1, 7, 14) if x or cual in MALAS]
    for intento, n in enumerate(donde, 1):
        kraken = DelMundo(v.m, {urls[n]: respuesta})
        que = "instruments" if n == 0 else sorted(v.todas)[n - 1]
        with pytest.raises(NoSeLee) as error:
            baja(c, kraken)
        assert str(error.value) == f"{que}: {fallo}"
        assert kraken.urls[-1] == urls[n]
        texto = (c.historia / RESERVA).read_text(encoding="utf-8")
        reserva = json.loads(texto)
        assert (reserva["estado"], reserva["fallo"]) == ("fallida", str(error.value))
        assert reserva["intento"] == intento and not v.secreto.sale(texto)
        assert {x.name for x in c.historia.iterdir()} == {RESERVA, ".turno"}
        with pytest.raises(NoSeLee, match="la reserva está fallida"):
            calienta.lectura(c.historia, c.cap, c.dec, VERSION)
    reserva, _ = baja(c, buenas)
    assert buenas.urls == urls
    assert (reserva["estado"], reserva["intento"]) == ("completada", len(donde) + 1)
    assert leida(c) == suyas(v, SABADO.date())


def test_without_contracts_there_is_no_history(c, v):
    with pytest.raises(NoSeLee, match="ningún contrato"):
        baja(c, DelMundo(v.m, {f"{API}/instruments": (200, b'{"instruments": []}')}))


def test_it_has_to_have_every_day_that_the_captures_have(c, v):
    """A page that is cut and does not say so would be found out when it could not be mended."""
    url = f"{VELAS}/trade/PF_CCCUSD/1d?from=1640995200&to=1800057599"
    dicho = v.m.responde(url)[1]
    for falta in (dicho["candles"][:-1], dicho["candles"][:60], []):
        cuerpo = json.dumps(dicho | {"candles": falta}).encode()
        with pytest.raises(NoSeLee, match=r"^PF_CCCUSD: faltan días que tiene la captura$"):
            baja(c, DelMundo(v.m, {url: (200, cuerpo)}))
    baja(c, DelMundo(v.m, {url: (200, json.dumps(dicho).encode())}))
    assert leida(c) == suyas(v, SABADO.date())


def test_without_a_daily_toma_there_is_nothing_to_compare_it_to(c):
    with pytest.raises(NoSeLee, match="ninguna toma diaria"):
        baja(c, DelMundo(Vida(c.cap).el(SABADO.date())))


def test_a_contract_without_candles_is_there_without_them(c, v):
    v.todas["PF_ZZZUSD"] = {}
    v.m.perpetuo("PF_ZZZUSD", 3)
    baja(c, DelMundo(v.el(SABADO.date())))
    assert leida(c)["PF_ZZZUSD"] == {}


def test_wherever_it_dies_it_is_whole_or_it_is_made_again(c, v, tmp_path):
    """Every writing of the download. If it does not say that it is complete, nobody reads it."""
    pasos = 0
    for n in range(1, 40):
        suya = SimpleNamespace(historia=tmp_path / str(n), cap=c.cap, dec=tmp_path / f"d{n}")
        suya.historia.mkdir()
        suya.dec.mkdir()
        try:
            baja(suya, DelMundo(v.m), ops=Falla(n))
            pasos = n - 1
            break
        except (NoSeLee, PersistenceError) as error:
            assert not v.secreto.sale(str(error))
        estado = calienta.reserva(suya.historia).get("estado")
        if estado == "completada":
            assert leida(suya) == suyas(v, SABADO.date())
            continue
        with pytest.raises(NoSeLee, match="no hay historia"):
            calienta.lectura(suya.historia, suya.cap, suya.dec, VERSION)
        assert not [*suya.dec.glob("*/*")]
        assert baja(suya, DelMundo(v.m))[0]["estado"] == "completada"
        assert leida(suya) == suyas(v, SABADO.date())
    assert pasos == 12


def test_it_fits_between_the_tomas():
    """A second after another of two days: no toma begins nor is at work until it has ended."""
    cero = a_las_cero(ARRANQUE)
    suyas = [
        (cero + d * DIA + empieza, cero + d * DIA + empieza + timedelta(seconds=captura.PLAZO[x]))
        for d in (-1, 0, 1, 2)
        for x, horas in (
            ("horaria", [timedelta(hours=h, seconds=40) for h in range(24)]),
            ("horaria", [timedelta(hours=8, minutes=20, seconds=40)]),
            ("diaria", [timedelta(minutes=3, seconds=40)]),
        )
        for empieza in horas
    ]
    caben = [cero + timedelta(seconds=7 * i) for i in range(2 * 86400 // 7)]
    caben = [t for t in caben if calienta.cabe(t)]
    dura = timedelta(seconds=calienta.PLAZO)
    assert not [t for t in caben for a, b in suyas if a <= t + dura and t <= b]
    for h in range(48):  # and there is room in every hour, with the longest wait
        de_la_hora = [t for t in caben if cero + timedelta(hours=h) <= t]
        assert de_la_hora[0] - (cero + timedelta(hours=h)) < timedelta(minutes=13)


@pytest.mark.parametrize(
    ("llega", "empieza"),
    [
        (utc(2027, 1, 16, 12, 55), utc(2027, 1, 16, 13, 2, 40)),
        (utc(2027, 1, 15, 23, 50), utc(2027, 1, 16, 0, 12, 40)),
        (utc(2027, 1, 16, 8, 12), utc(2027, 1, 16, 8, 22, 40)),
        (utc(2027, 1, 16, 12, 30), utc(2027, 1, 16, 12, 30)),
    ],
)
def test_it_waits_for_its_moment(c, v, llega, empieza):
    kraken = DelMundo(v.m)
    reserva, _ = baja(c, kraken, t0=llega)
    espera = llega + timedelta(seconds=kraken.pedidas[0][0]) - empieza
    # It looks every ten seconds; and then, as any toma, it lets five go by before it asks.
    assert timedelta(seconds=5) <= espera <= timedelta(seconds=15)
    assert reserva["hasta"] == "2027-01-15"


@pytest.mark.parametrize("cual", ["cap", "historia"])
def test_it_does_not_ask_while_another_does(c, v, cual):
    kraken = DelMundo(v.m)
    with (
        captura.una_sola(getattr(c, cual)),
        pytest.raises(NoSeLee, match="esta no pregunta nada"),
    ):
        baja(c, kraken)
    assert not kraken.pedidas and not (c.historia / RESERVA).exists()


def test_no_toma_asks_while_it_does(c, v):
    async def otra(segundos):
        with pytest.raises(OSError, match="otra toma"), captura.una_sola(c.cap):
            pass
        await calienta.asyncio.sleep(segundos)

    assert baja(c, DelMundo(v.m), duerme=otra)[0]["estado"] == "completada"


def test_with_the_disk_almost_full_nothing_is_asked(c, v):
    kraken = DelMundo(v.m)
    with pytest.raises(NoSeLee, match="disco"):
        baja(c, kraken, libre=lambda _: captura.LIBRE - 1)
    assert not kraken.pedidas and not (c.historia / RESERVA).exists()


# What it decides (SB2).

LUNES = date(2024, 1, 1)
DIAS, PRIMERA, EMPIEZA = 276, 200, 259  # the start is a Monday: 16 Sep 2024


class Pasa:
    """A random market, and what each daily toma of it would have said: some tomas are missing,
    some come without contracts, and some without the candles of one. Contracts are born, die, and
    are allowed or not."""

    def __init__(
        self, semilla: int, *, sueltas: bool, faltan: Iterable[int] = (), contratos: int = 16
    ):
        r = random.Random(semilla)
        cifras = np.stack(mercado(semilla, DIAS, contratos), axis=-1)
        self.velas = {
            f"PF_{j:03}USD": {
                LUNES + int(i) * DIA: Dia(*map(float, cifras[i, j]))
                for i in np.flatnonzero(~np.isnan(cifras[:, j, 1]))
            }
            for j in range(contratos)
        }
        self.velas = {s: suyas for s, suyas in self.velas.items() if suyas}
        self.tomas: list[Toma] = []
        self.trajo: dict[tuple[str, date], date] = {}  # the first toma that brought a candle
        self.abiertos: dict[date, frozenset[str]] = {}
        europa = {s: r.random() > 0.1 for s in self.velas}
        for n in range(PRIMERA, DIAS):
            dia = LUNES + n * DIA
            for s in europa:
                europa[s] ^= r.random() < 0.01
            if n in faltan or r.random() < 0.1:
                continue
            # Kraken still tells of one for some weeks after its last day.
            hay = [s for s, x in self.velas.items() if min(x) <= dia <= max(x) + 40 * DIA]
            vivos = {s for s in hay if dia <= max(self.velas[s]) + DIA}
            if sueltas and r.random() < 0.05:
                hay = []
            calla = {s for s in hay if sueltas and r.random() < 0.05}
            abiertos = {s for s in hay if s in vivos and europa[s]}
            self.tomas.append(self.toma(dia, hay, calla, abiertos))
            for s in hay if hay else ():
                for x in self.velas[s] if s not in calla else ():
                    if dia - 30 * DIA <= x < dia:
                        self.trajo.setdefault((s, x), dia)
            if hay:
                self.abiertos[dia] = frozenset(abiertos)

    def toma(self, dia, hay, calla, abiertos) -> Toma:
        cuando = a_las_cero(dia) + DIARIA
        dice = {
            f"{VELAS}/trade/{s}/1d?from=0": {
                "candles": [
                    {"time": int(a_las_cero(x).timestamp()) * 1000, "open": repr(o.abre),
                     "close": repr(o.cierra), "volume": repr(o.volumen)}
                    for x, o in self.velas[s].items()
                    if dia - 30 * DIA <= x <= dia  # the last one is being made
                ]
            }
            for s in hay if s not in calla
        }  # fmt: skip
        if hay:
            dice[f"{API}/instruments"] = {
                "instruments": [
                    {"symbol": s, "category": "Layer 1", "tradeable": True,
                     "platformsPermitted": ["europa"] if s in abiertos else []}
                    for s in hay
                ]
            }  # fmt: skip
        respuestas = {url: Respuesta(x, cuando, cuando) for url, x in dice.items()}
        return Toma("diaria", a_las_cero(dia), cuando, f"toma del {dia}", respuestas)

    def hasta(self, n: int) -> Pasado:
        """The history, if the day number ``n`` was the last one."""
        fin = LUNES + n * DIA
        velas = {s: {d: x for d, x in suyas.items() if d <= fin} for s, suyas in self.velas.items()}
        return Pasado(fin, {s: suyas for s, suyas in velas.items() if suyas})

    def a_mano(self, n: int) -> Decisiones:
        """The same, made for each day with the definition: what was known, and who was allowed."""
        fin, arranque = LUNES + n * DIA, LUNES + EMPIEZA * DIA
        primero = min(d for suyas in self.velas.values() for d in suyas)
        dias: dict[date, Any] = {}
        semanas: dict[date, Semana] = {}

        def permitidos(dia: date) -> frozenset[str]:
            return self.abiertos[min(d for d in self.abiertos if d >= dia)]

        for toma in self.tomas:
            dia = toma.de.date()
            if dia not in self.abiertos or dia < arranque:
                continue
            sabe = {
                s: {
                    d: x
                    for d, x in suyas.items()
                    if d < dia and (d <= fin or self.trajo.get((s, d), date.max) <= dia)
                }
                for s, suyas in self.velas.items()
            }
            hoy = Panel(primero, (dia - primero).days, sabe, permitidos)
            pesos = {s: Decimal(repr(w)) for s, w in hoy.del_dia().items() if w}
            dias[dia] = (toma.huella, pesos)
            lunes = dia - dia.weekday() * DIA
            if lunes not in semanas:
                x = Panel(primero, (lunes - primero).days, sabe, permitidos).de_la_semana()
                semanas[lunes] = Semana(
                    toma.huella, tuple(sorted(x.compra)), tuple(sorted(x.vende)),
                    Decimal(repr(x.ka)), Decimal(repr(x.kc)),
                )  # fmt: skip
        return Decisiones(dias, semanas)


def decide(p: Pasa, n: int, ya: Decisiones | None = None, cuantas: int = 10**9) -> Decisiones:
    return calienta.decide(p.hasta(n), p.tomas[:cuantas], LUNES + EMPIEZA * DIA, ya)


@pytest.mark.parametrize(
    ("semilla", "hasta", "faltan"),
    [
        (1, 258, ()),
        (2, 231, (259, 260, 274)),  # the first two days, and the first one of a month
        (3, 199, (266,)),  # a Monday
        (4, 214, range(215, 240)),  # nothing until the last day that would fill the hole
    ],
)
def test_sb2_it_decides_with_what_was_known_and_nothing_else(semilla, hasta, faltan):
    p = Pasa(semilla, sueltas=True, faltan=faltan)
    hecho = decide(p, hasta)
    assert hecho == p.a_mano(hasta)
    assert len(hecho.dias) >= 8 and 2 <= len(hecho.semanas) <= 3
    assert any(pesos for _, pesos in hecho.dias.values())
    for dia, (toma, _) in hecho.dias.items():
        assert toma == f"toma del {dia}" and dia >= LUNES + EMPIEZA * DIA


def test_sb2_it_is_the_same_whatever_the_day_the_history_ends():
    """With enough contracts for the two pieces to have moved."""
    p = Pasa(7, sueltas=False, contratos=30)
    de_una_vez = decide(p, EMPIEZA - 1)
    for hasta in (199, 231):
        assert decide(p, hasta) == de_una_vez
    assert all(x.ka > 0 and x.kc > 0 for x in de_una_vez.semanas.values())
    assert any(len(x.compra) == len(x.vende) == 4 for x in de_una_vez.semanas.values())


def test_sb2_a_day_after_another_or_all_at_once():
    """What comes later changes nothing of what was decided, and a run that was missed is made up
    for by the next one."""
    p = Pasa(7, sueltas=True)
    entera = decide(p, 240)
    ya = Decisiones()
    for cuantas in range(40, len(p.tomas) + 1, 3):
        nuevas = decide(p, 240, ya, cuantas)
        assert not nuevas.dias.keys() & ya.dias.keys()
        assert not nuevas.semanas.keys() & ya.semanas.keys()
        ya = Decisiones({**ya.dias, **nuevas.dias}, {**ya.semanas, **nuevas.semanas})
    ultimas = decide(p, 240, ya)
    assert Decisiones({**ya.dias, **ultimas.dias}, {**ya.semanas, **ultimas.semanas}) == entera
    assert decide(p, 240, entera) == Decisiones()


def test_nothing_is_decided_before_the_start_nor_from_the_end_on(monkeypatch):
    p = Pasa(8, sueltas=False)
    dias = [x.de.date() for x in p.tomas]
    fin = LUNES + (EMPIEZA + 7) * DIA
    monkeypatch.setattr(calienta, "ACABA", fin)
    hecho = decide(p, 240)
    assert [*hecho.dias] == [d for d in dias if LUNES + EMPIEZA * DIA <= d < fin]
    assert [*hecho.semanas] == [LUNES + EMPIEZA * DIA]


def test_what_a_toma_says_of_a_day_that_is_not_over_is_not_looked_at():
    """Nor what it says again of one that was known."""
    dia = LUNES + 100 * DIA
    velas = {"PF_AUSD": {LUNES: Dia(1, 1, 1), dia - 2 * DIA: Dia(2, 2, 2)}}
    pasado = Pasado(dia - 2 * DIA, velas)
    dice = {
        dia - 3 * DIA: 7.0, dia - 2 * DIA: 8.0, dia - DIA: 3.0, dia: 4.0, dia + DIA: 5.0,
    }  # fmt: skip
    for cuanto, de in ((1, dia), (10, dia + 2 * DIA)):
        candles = [
            {"time": int(a_las_cero(d).timestamp()) * 1000, "open": str(x * cuanto),
             "close": str(x * cuanto), "volume": "1"}
            for d, x in dice.items()
        ]  # fmt: skip
        url, t = f"{VELAS}/trade/PF_AUSD/1d?from=0", a_las_cero(de)
        pasado.mira(Toma("diaria", t, t, "x", {url: Respuesta({"candles": candles}, t, t)}))
    assert {d: x.cierra for d, x in velas["PF_AUSD"].items()} == {
        LUNES: 1, dia - 2 * DIA: 2, dia - DIA: 3, dia: 40, dia + DIA: 50,
    }  # fmt: skip


@pytest.mark.parametrize(
    "vela",
    [("0", "1", "1"), ("1", "0", "1"), ("1", "1e400", "1"), ("1e-400", "1", "1"),
     ("1", "1", "1e400")],
)  # fmt: skip
def test_a_candle_that_is_not_one_for_the_signals_is_not_there(vela):
    numeros = calienta.Vela(*map(Decimal, vela))
    assert calienta._dia(numeros) is None
    assert calienta._dia(calienta.Vela(*map(Decimal, ("1", "2", "0")))) == Dia(1, 2, 0)


# A reading, and what comes out of it (SB3).


def anotadas(c) -> list[dict[str, Any]]:
    return [
        json.loads(x)
        for f in sorted(c.dec.glob("*/indice.jsonl"))
        for x in f.read_text(encoding="utf-8").splitlines()
    ]


def lectura(c, cuando: datetime) -> Decisiones:
    return calienta.lectura(c.historia, c.cap, c.dec, VERSION, ahora=lambda: cuando)


def todo_lo_que_hay(c) -> str:
    """Of the folder of the decisions, every byte, also of a file left half-way; and of that of the
    history, what is not it."""

    def dice(ruta: Path) -> str:
        cuerpo = ruta.read_bytes()
        if cuerpo.startswith(b"\x1f\x8b"):
            cuerpo = zlib.decompressobj(wbits=31).decompress(cuerpo)
        return ruta.name + cuerpo.decode(errors="replace")

    return "\n".join(map(dice, [*filter(Path.is_file, c.dec.rglob("*")), c.historia / RESERVA]))


def test_each_day_is_decided_and_each_reading_is_noted(c, v):
    """From the download to the files, a day after another; with one toma that did not come."""
    baja(c, DelMundo(v.el(SABADO.date())))
    todas = {}
    for n in range(-1, 9):
        dia = ARRANQUE + n * DIA
        if n != 3:
            v.diaria(dia)
        nuevas = lectura(c, a_las(dia, 0, 20))
        assert [*nuevas.dias] == ([dia] if n >= 0 and n != 3 else [])
        assert [*nuevas.semanas] == ([dia] if n in (0, 7) else [])
        todas |= nuevas.dias
    assert lectura(c, a_las(ARRANQUE + 8 * DIA, 9)) == Decisiones()  # one more, by hand
    juntas = lee(c.dec, ETIQUETA)
    assert juntas.dias == todas and len(juntas.semanas) == 2
    assert all(x.ka > 0 and x.kc > 0 and len(x.vende) == 4 for x in juntas.semanas.values())
    lineas = anotadas(c)
    lecturas = [x for x in lineas if x["fuente"] == "lectura"]
    decide = [x for x in lineas if x["fuente"] == "decide"]
    assert len(lecturas) == len(decide) == 11
    reserva = json.loads((c.historia / RESERVA).read_bytes())
    for x, y in zip(lecturas, decide, strict=True):
        assert x == {
            "fuente": "lectura", "version": ETIQUETA, "empezada": y["empezada"],
            "desde": PRINCIPIO.isoformat(), "hasta": "2027-01-15", "contratos": 14,
            "huella": reserva["sha256"],
            "bajada": {k: reserva[k] for k in ("version", "intento", "empezada", "acabada")},
        }  # fmt: skip
        assert set(y) == {
            "fuente", "version", "empezada", "dias", "semanas", "sha256", "archivo",
        }  # fmt: skip
        ruta = c.dec / y["empezada"][:10] / y["archivo"]
        version, suyas = de_los_bytes(gzip.decompress(ruta.read_bytes()))
        assert version == ETIQUETA and (len(suyas.dias), len(suyas.semanas)) == (
            y["dias"], y["semanas"],
        )  # fmt: skip
    for x in juntas.semanas.values():  # by their names: their order would say who moves the most
        assert [*x.compra] == sorted(x.compra) and [*x.vende] == sorted(x.vende)
        assert x.vende > x.compra  # in this market, those that are called later move more
    assert not v.secreto.sale(todo_lo_que_hay(c))
    assert v.secreto.sale(json.dumps(leida(c)))  # and if they were there, it would be seen


def test_a_reading_is_noted_before_it_is_made(c, v, monkeypatch):
    baja(c, DelMundo(v.el(SABADO.date())))

    def corte(*_):
        assert [x["fuente"] for x in anotadas(c)] == ["lectura"]
        raise KeyboardInterrupt

    monkeypatch.setattr(calienta, "abre", corte)
    with pytest.raises(KeyboardInterrupt):
        lectura(c, a_las(ARRANQUE, 0, 20))
    assert len(anotadas(c)) == 1


def test_if_it_cannot_be_noted_it_is_not_read(c, v, monkeypatch):
    baja(c, DelMundo(v.el(SABADO.date())))
    monkeypatch.setattr(calienta, "abre", lambda *_: pytest.fail("it has been read"))
    for n in range(1, 4):  # the folder of the day, its index, and its folder again
        salida = c.dec / str(n)
        salida.mkdir()
        with pytest.raises(OSError, match="corte"):
            calienta.lectura(c.historia, c.cap, salida, VERSION, ops=Falla(n))


def rehuella(c, cambia) -> None:
    """A history that is another one, with the reservation of this other one."""
    cuerpo = gzip.decompress((c.historia / HISTORIA).read_bytes())
    nuevo = gzip.compress(cambia(cuerpo), mtime=0)
    (c.historia / HISTORIA).write_bytes(nuevo)
    suya = json.loads((c.historia / RESERVA).read_bytes())
    suya["sha256"] = hashlib.sha256(nuevo).hexdigest()
    (c.historia / RESERVA).write_text(json.dumps(suya), encoding="utf-8")


def una_vela(cuerpo: bytes) -> bytes:
    """One of the numbers of the last contract."""
    return re.findall(rb'"(\d+\.\d{12})"', cuerpo)[-1]


ESTROPEA: Mapping[str, Any] = {
    "otra huella": lambda c: (c.historia / HISTORIA).write_bytes(b"nada"),
    "un número que no lo es": lambda c: rehuella(
        c, lambda x: x.replace(una_vela(x), b"x" + una_vela(x))
    ),
    "una línea cortada": lambda c: rehuella(c, lambda x: x[:-30]),
    "una línea de menos": lambda c: rehuella(c, lambda x: b"\n".join(x.splitlines()[:-1])),
    "otro formato": lambda c: rehuella(c, lambda x: x.replace(b'"historia": 1', b'"historia": 2')),
    "un día que no existe": lambda c: rehuella(
        c, lambda x: x.replace(b"2026-12-31", b"2026-12-32")
    ),
    "sin reserva": lambda c: (c.historia / RESERVA).unlink(),
    "una reserva que no se lee": lambda c: (c.historia / RESERVA).write_bytes(b"{"),
    "una reserva con otro estado": lambda c: (c.historia / RESERVA).write_bytes(b'{"estado": "x"}'),
    "una reserva sin fechas": lambda c: (c.historia / RESERVA).write_bytes(
        b'{"estado": "completada"}'
    ),
    "una toma estropeada": lambda c: next(c.cap.glob("*/*.gz")).write_bytes(gzip.compress(b"{}")),
    "una decisión estropeada": lambda c: next(c.dec.glob("*/decide_*.gz")).write_bytes(
        gzip.compress(b"{}")
    ),
}


def manda(monkeypatch, c, orden: str) -> int:
    opciones = ["x", orden, "--historia", str(c.historia), "--capturas", str(c.cap)]
    monkeypatch.setattr(sys, "argv", opciones + ["--salida", str(c.dec)] * (orden == "decide"))
    return calienta.main()


@pytest.fixture
def congelada(monkeypatch):
    monkeypatch.setattr(congelado, "lee", lambda: VERSION)
    monkeypatch.setattr(congelado, "solo_lo_congelado", lambda: None)


@pytest.fixture
def hecha(c, v, congelada, monkeypatch, capsys) -> Vida:
    """Downloaded, and with its first day decided."""
    baja(c, DelMundo(v.el(SABADO.date())))
    v.diaria(ARRANQUE)
    assert manda(monkeypatch, c, "decide") == 0
    dicho = capsys.readouterr()
    assert "dias=1" in dicho.out and "semanas=1" in dicho.out and not dicho.err
    assert not v.secreto.sale(dicho.out + todo_lo_que_hay(c))
    v.diaria(ARRANQUE + DIA)
    return v


@pytest.mark.parametrize("cual", ESTROPEA)
def test_sb3_nothing_comes_out_when_what_it_reads_is_damaged(c, hecha, monkeypatch, capsys, cual):
    ESTROPEA[cual](c)
    antes = len([x for x in anotadas(c) if x["fuente"] == "decide"])
    assert manda(monkeypatch, c, "decide") == 1
    dicho = capsys.readouterr()
    assert dicho.err.startswith("decide: ") and len(dicho.err.splitlines()) == 1
    assert len([x for x in anotadas(c) if x["fuente"] == "decide"]) == antes
    assert not hecha.secreto.sale(dicho.out + dicho.err)


@pytest.mark.parametrize(
    "falla", [ValueError, KeyError, ZeroDivisionError, MemoryError, RecursionError, AssertionError]
)
@pytest.mark.parametrize("donde", ["del_dia", "de_la_semana", "_sola_a", "_elige"])
def test_sb3_an_error_says_what_it_is_and_not_what_it_saw(
    c, hecha, monkeypatch, capsys, falla, donde
):
    """Its words may have a figure: they are not said."""
    cifra = f"500.{min(hecha.secreto.cifras)}"
    monkeypatch.setattr(calienta, "lee", lambda *_: Decisiones())  # all of it again

    def casca(*_):
        raise falla(cifra)

    monkeypatch.setattr(Panel, donde, casca)
    assert manda(monkeypatch, c, "decide") == 1
    dicho = capsys.readouterr()
    assert dicho.err == f"decide: {falla.__name__}\n" and not dicho.out
    assert not hecha.secreto.sale(todo_lo_que_hay(c).partition(HISTORIA)[0])


def test_sb3_a_disk_that_fails_leaves_nothing_else(c, hecha, monkeypatch, capsys):
    """At each step of each writing; and the next run decides what was left."""
    bien = 0
    for n in range(1, 30):
        corta = Falla(n)
        with monkeypatch.context() as m:
            for paso in ("write", "fsync_file", "rename", "fsync_directory"):
                m.setattr(calienta.REAL, paso, getattr(corta, paso), raising=False)
            hecho = manda(m, c, "decide")
        dicho = capsys.readouterr()
        assert not hecha.secreto.sale(dicho.out + dicho.err + todo_lo_que_hay(c))
        if hecho == 0 and corta.pasos < n:
            bien = n
            break
    assert bien > 6
    assert [*lee(c.dec, ETIQUETA).dias] == [ARRANQUE, ARRANQUE + DIA]


def test_sb3_a_download_that_fails_says_as_little(c, v, congelada, monkeypatch, capsys):
    cifra = v.secreto(3)
    for error, dice in ((ValueError(cifra), "ValueError"), (NoSeLee("PF_X: 5xx"), "PF_X: 5xx")):

        async def casca(*_, error=error):
            raise error

        monkeypatch.setattr(calienta, "_baja", casca)
        assert manda(monkeypatch, c, "baja") == 1
        dicho = capsys.readouterr()
        assert (dicho.out, dicho.err) == ("", f"baja: {dice}\n")


def test_a_download_that_ends_says_how_many(c, congelada, monkeypatch, capsys):
    async def hecha(*_):
        return {"contratos": 188, "intento": 2, "desde": "2022-03-23", "sha256": "x"}

    monkeypatch.setattr(calienta, "_baja", hecha)
    assert manda(monkeypatch, c, "baja") == 0
    dicho = capsys.readouterr()
    assert "contratos=188" in dicho.out and "intento=2" in dicho.out and "2022" not in dicho.out


@pytest.mark.parametrize("orden", ["baja", "decide"])
def test_without_the_freeze_it_does_nothing(c, orden):
    """SB3. In a new Python, as it would be on the server: today there is no frozen version."""
    hecho = subprocess.run(
        [sys.executable, "-m", "kbot.sombra.calienta", orden, "--historia", str(c.historia),
         "--capturas", str(c.cap), *(["--salida", str(c.dec)] * (orden == "decide"))],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    assert hecho.returncode == 1 and not hecho.stdout
    assert "no está congelado" in hecho.stderr and "Traceback" not in hecho.stderr
    assert not any(x for carpeta in vars(c).values() for x in carpeta.iterdir())


def test_the_frozen_one_decides_by_itself(c, v, tmp_path):
    """A copy of what is frozen, and of nothing else; and as soon as it is another, it stops."""
    raiz = copia(tmp_path / "congelada")
    git(raiz, "init", "-q")
    git(raiz, "config", "core.autocrlf", "false")
    git(raiz, "add", ".")
    git(raiz, "commit", "-qm", "uno")
    git(raiz, "tag", ETIQUETA)
    congela(raiz, ETIQUETA, ARRANQUE, A_TIEMPO)
    baja(c, DelMundo(v.el(SABADO.date())))
    v.diaria(ARRANQUE)

    def corre() -> Any:
        return subprocess.run(
            [sys.executable, "-m", "kbot.sombra.calienta", "decide", "--historia",
             str(c.historia), "--capturas", str(c.cap), "--salida", str(c.dec)],
            capture_output=True, text=True, encoding="utf-8", check=False, cwd=tmp_path,
            env=os.environ | {"PYTHONPATH": str(raiz / "src")},
        )  # fmt: skip

    hecho = corre()
    assert (hecho.returncode, hecho.stderr) == (0, ""), hecho.stderr
    assert [*lee(c.dec, ETIQUETA).dias] == [ARRANQUE]
    assert not v.secreto.sale(hecho.stdout + todo_lo_que_hay(c))
    with (raiz / "src/kbot/sombra/senales.py").open("a", encoding="utf-8") as f:
        f.write("\nVOL_A = 0.3\n")
    hecho = corre()
    assert hecho.returncode == 1 and "senales.py" in hecho.stderr
    assert len(anotadas(c)) == 2


# From the download to the checker.

MAS = {x: 3 for x in ("AVAX", "DOT", "LTC", "UNI", "AAVE", "NEAR", "ATOM", "TRX")}


class ConLector(azar.Azar):
    """A world of those, whose days are decided by the reader."""

    def __init__(self, c: Any, semilla: int, cuando: Any):
        super().__init__(c.cap, semilla, cuando)
        self.c = c
        for i, (moneda, precio) in enumerate(self.precio.items()):
            suyas, cierra = self.m.velas[f"PF_{moneda}USD"], float(precio)
            for n in range(200):  # from the day before, backwards
                abre = cierra * math.exp(self.r.gauss(0, 0.004 * (i + 1)))
                suyas[self.arranque - (n + 1) * DIA] = (abre, cierra, 1000)
                cierra = abre

    def decide(self, dia: date) -> None:
        for moneda in self.precio:
            s = f"PF_{moneda}USD"
            if s in self.m.velas:
                ahora = self.precio[moneda] * self.cerca(0.003)
                abria = self.m.velas[s].get(dia - DIA, (ahora,))[0]
                self.m.velas[s][dia - DIA] = (abria, self.precio[moneda], 1000)
                if self.r.random() >= self.falla / 2:
                    self.m.velas[s][dia] = (ahora, ahora, 1000)
        self.m.diaria(dia)
        calienta.lectura(
            self.c.historia, self.c.cap, self.c.dec, congelado.Congelado(ETIQUETA, self.arranque),
            ahora=lambda: a_las(dia, 0, 20),
        )  # fmt: skip


@pytest.mark.parametrize("semilla", [3, 8])
def test_what_it_decides_is_what_the_account_does_and_the_checker_agrees(
    c, tmp_path, monkeypatch, semilla
):
    """The reader, the account and the checker, one after another, each with the files of the one
    before, in a rough world with an expiry in the middle."""
    monkeypatch.setattr(azar, "PRECIOS", azar.PRECIOS | MAS)
    arranque = date(2027, 3, 15)
    z = ConLector(c, semilla, (arranque, 16, (MARZO, JUNIO)))
    cuando = arranque - 2 * DIA
    velas = {s: dict(x) for s, x in z.m.velas.items()}
    for s, suyas in velas.items():
        z.m.velas[s] = {d: x for d, x in suyas.items() if d <= cuando}
    z.m.diaria(cuando)
    version = congelado.Congelado(ETIQUETA, arranque)
    baja(c, DelMundo(z.m), t0=a_las(cuando, 12, 10), version=version)
    z.m.velas.update(velas)
    z.entera()
    dicho = z.raiz(tmp_path / "raiz") / "config" / "sombra" / "declaraciones.json"
    hecho = rehace.rehace(c.cap, c.dec, rehace.declarado(dicho), ETIQUETA, arranque, z.hasta)
    salida = tmp_path / "sal"
    salida.mkdir()
    for nombre, cuerpo in rehace.archivos(hecho).items():
        (salida / nombre).write_bytes(cuerpo)
    assert "apuntes" in cuadra.cuadra(c.cap, salida, tmp_path / "raiz")
    suyas = {x["pieza"] for x in hecho.seguidor.cartera.libro if x["que"] == "orden"}
    assert {"A", "C"} <= suyas
