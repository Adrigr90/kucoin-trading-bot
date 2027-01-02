"""Weeks that never were: prices that go anywhere, books with holes, questions without an answer and
orders that nobody would give. They are for what has to hold whatever happens."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from kbot.sombra import rehace
from kbot.sombra.reglas import RAIZ
from kbot.sombra.sigue import a_las
from tests.unit.sombra.apoyo import DIA, EUROPA, HORA, MINUTO
from tests.unit.sombra.marcha import DICIEMBRE, JUNIO, MARZO, SEPTIEMBRE, VERSION, Marcha

D = Decimal
PRECIOS = {
    "XBT": 50000, "ETH": 2500, "SOL": 100, "ADA": "0.5", "XRP": 2, "LINK": 15, "DOGE": "0.1",
}  # fmt: skip
OTRA_TABLA = [
    {"numNonContractUnits": 0, "initialMargin": 0.2, "maintenanceMargin": 0.1},
    {"numNonContractUnits": 800, "initialMargin": 0.4, "maintenanceMargin": 0.25},
]
# When it starts, its days and what expires in them: thirty-two days before, so that a pair is
# opened. Up to the days around it, there are only three tomas a day.
DE_MARZO = (date(2027, 2, 22), 37, (MARZO, JUNIO))
LA_ULTIMA = (date(2027, 8, 23), 41, (SEPTIEMBRE, DICIEMBRE))


class Azar:
    """A seed is a world."""

    def __init__(self, raiz: Path, semilla: int, cuando: Any = DE_MARZO):
        self.r = random.Random(semilla)
        self.arranque, self.cuantos, vencen = cuando
        self.g = Marcha(raiz, self.arranque)
        self.m = self.g.m
        r = self.r
        # How rough the world is: how much it moves, and how often something is missing.
        self.mueve = r.choice([0.002, 0.008, 0.02])
        self.falla = r.choice([0, 0, 0.02, 0.08])
        self.hondo = r.choice([2_000, 20_000, 10**7])  # dollars at each price of a book
        self.prima = D(str(r.choice([1, 1.01, 1.03, 1.06])))
        self.precio = {m: D(str(p)) for m, p in PRECIOS.items()}
        for moneda, precio in self.precio.items():
            tabla = r.choice([EUROPA, EUROPA, OTRA_TABLA, None])
            self.m.perpetuo(
                f"PF_{moneda}USD", precio,
                contractValueTradePrecision=r.choice([0, 1, 4]) if precio < 100 else 4,
                marginSchedules={"europa": {"retail": tabla}} if tabla else {},
            )  # fmt: skip
        for moneda in ("XBT", "ETH"):
            for vence in vencen:
                self.m.trimestral(moneda, vence, self.precio[moneda])
            self.m.contado(moneda, self.precio[moneda])
        self.vencen = vencen
        # What does not happen every day: in one world of each four, and when.
        raro = (self.se_va, self.falta_un_dia, self.no_es_de_europa, self.sin_contado, self.salta)
        self.pasa: dict[int, Callable[[], None]] = {
            r.randrange(1, self.cuantos - 1): que for que in raro if r.random() < 0.25
        }
        self.vuelve: dict[str, Any] = {}  # the contract that will be in the list again
        self.sin_libro: set[str] = set()
        self.oficiales: dict[str, Decimal] = {}
        cuando = self.arranque + r.randrange(self.cuantos) * DIA
        self.sexta = (cuando, "ya no están") if r.random() < 0.05 else None

    def se_va(self) -> None:
        self.m.retira(self.r.choice(sorted(self.m.contratos)))

    def falta_un_dia(self) -> None:
        cual = self.r.choice(sorted(self.m.contratos))
        self.vuelve = {cual: self.m.contratos.pop(cual)}

    def no_es_de_europa(self) -> None:
        self.m.contratos[self.r.choice(sorted(self.m.contratos))]["platformsPermitted"] = []

    def sin_contado(self) -> None:
        self.sin_libro.add(self.r.choice(["XBT", "ETH"]))

    def salta(self) -> None:
        """What a pair loses with its future has to come out of its coins."""
        cuanto = D(self.r.choice(["0.6", "1.3", "1.8"]))
        for moneda in ("XBT", "ETH"):
            self.precio[moneda] *= cuanto

    def anda(self, cuanto: float = 1) -> None:
        """An hour goes by: another price, another rate and another book for each one."""
        r = self.r
        todas = r.gauss(0, self.mueve * cuanto)
        for moneda in self.precio:
            sube = D(str(round(1 + todas + r.gauss(0, self.mueve * cuanto), 5)))
            self.precio[moneda] = (self.precio[moneda] * max(sube, D("0.5"))).quantize(D("1e-7"))
        for simbolo, ticker in self.m.tickers.items():
            precio = self.precio[simbolo[3:].split("USD")[0]]
            de_lejos = simbolo.startswith("FF_") and not simbolo.endswith(
                f"{self.vencen[0]:%y%m%d}"
            )
            ticker["indexPrice"] = precio
            medio = precio * (self.prima if de_lejos else 1) * self.cerca(0.001)
            ticker["markPrice"] = medio * self.cerca(0.0005)
            ticker["fundingRate"] = str(medio * D(str(round(r.gauss(0, 2e-5), 9))))
            self.m.libros[simbolo] = self.libro(medio)
            for campo in ("markPrice", "fundingRate"):
                if r.random() < self.falla / 2:
                    ticker[campo] = None
            ticker["suspended"] = r.random() < self.falla / 4
        for moneda in ("XBT", "ETH"):
            suyo = self.libro(self.precio[moneda] * self.cerca(0.001))
            self.m.libros[moneda] = ([], []) if moneda in self.sin_libro else suyo

    def cerca(self, ancho: float) -> Decimal:
        return D(str(round(1 + self.r.gauss(0, ancho), 6)))

    def libro(self, medio: Decimal) -> tuple[list[Any], list[Any]]:
        """Some prices at each side, in any order; at times, none."""
        r, lados = self.r, []
        for signo in (-1, 1):
            precio, lado = medio * (1 + signo * D("0.0002")), []
            for _ in range(r.choice([1, 3, 6])):
                cuanto = D(str(round(self.hondo * r.random(), 2))) / medio
                lado.append([precio.quantize(D("1e-7")), cuanto.quantize(D("1e-6"))])
                precio *= 1 + signo * D(str(round(r.random() * 0.004, 6)))
            r.shuffle(lado)
            lados.append([] if r.random() < self.falla / 2 else lado)
        return lados[0], lados[1]

    def decide(self, dia: date) -> None:
        """What the reader says, and the opening of the day, which is not the price of now."""
        r = self.r
        suyos = [f"PF_{m}USD" for m in self.precio]
        for simbolo in suyos:
            abre = self.precio[simbolo[3:-3]] * self.cerca(0.003)
            if r.random() >= self.falla / 2 and simbolo in self.m.velas:
                self.m.velas[simbolo][dia] = (abre, abre, 1000)
        pesos = {s: str(round(r.random() * 0.15, 6)) for s in r.sample(suyos, r.randint(0, 4))}
        sorteo = r.sample(suyos, 4)
        ka, kc = (str(round(r.random(), 6)) for _ in range(2))
        self.g.diaria(dia, pesos, compra=sorteo[:2], vende=sorteo[2:], ka=ka, kc=kc)

    def vence(self, dia: date) -> None:
        """The index around an expiry; at times, without one of its minutes, or with what Kraken
        said that it had been, inside of them or not."""
        for moneda in ("XBT", "ETH"):
            if self.r.random() < 0.15:
                suyo = self.precio[moneda] * self.cerca(0.003)
                self.oficiales[f"FF_{moneda}USD_{dia:%y%m%d}"] = suyo
            ancho = D(self.r.choice(["0.004", "0.05"]))
            self.g.minutos(moneda, dia, self.precio[moneda], self.precio[moneda] * ancho)
            if self.r.random() < 0.15:
                del self.m.minutos[moneda][a_las(dia, 7, 30 + self.r.randrange(30))]

    def entera(self) -> Marcha:
        """All of it, hour by hour, to the end."""
        r, g = self.r, self.g
        g.antes()
        for i in range(self.cuantos):
            dia = self.arranque + i * DIA
            self.m.contratos |= self.vuelve
            self.vuelve = {}
            if i in self.pasa:
                self.pasa[i]()
            de_cerca = i < 2 or dia >= self.vencen[0] - 2 * DIA
            for hora in range(24) if de_cerca else (0, 1, 12):
                if i == self.cuantos - 1 and hora == 3:
                    return g
                self.anda()
                if dia == self.vencen[0] and hora == 8:
                    self.vence(dia)
                if r.random() >= self.falla:
                    g.m.horaria(a_las(dia) + hora * HORA)
                if hora == 0 and r.random() >= self.falla:
                    self.decide(dia)
                if hora == 8 and r.random() >= self.falla:
                    self.anda(0.3)
                    g.m.horaria(a_las(dia, 8) + 20 * MINUTO)
        return g

    @property
    def hasta(self) -> Any:
        return a_las(self.arranque) + timedelta(days=self.cuantos - 1, hours=3)

    def raiz(self, raiz: Path) -> Path:
        """What is not of a toma: the numbers of the portfolio, and what is declared by hand."""
        carpeta, nombre = raiz / "config" / "sombra", "cartera66.json"
        carpeta.mkdir(parents=True)
        (carpeta / nombre).write_bytes((RAIZ / "config" / "sombra" / nombre).read_bytes())
        dice = {"fuente": "https://kraken.com/x", "escrito": "2027-10-02"}
        sexta = self.sexta and {"desde": self.sexta[0].isoformat(), "que": self.sexta[1]} | dice
        entregas = {s: {"precio": str(x)} | dice for s, x in self.oficiales.items()}
        (carpeta / "declaraciones.json").write_text(
            json.dumps({"entregas": entregas, "parada_6": sexta}), encoding="utf-8"
        )
        return raiz


def hecha(carpeta: Path, semilla: int, cuando: Any = DE_MARZO) -> rehace.Hecho:
    """A world from its seed, and all that comes out of it: ``cap``, ``dec``, ``raiz``, ``sal``."""
    azar = Azar(carpeta / "cap", semilla, cuando)
    azar.entera().decide(carpeta / "dec")
    dicho = rehace.declarado(
        azar.raiz(carpeta / "raiz") / "config" / "sombra" / "declaraciones.json"
    )
    hecho = rehace.rehace(
        carpeta / "cap", carpeta / "dec", dicho, VERSION, azar.arranque,
        None if cuando is LA_ULTIMA else azar.hasta,
    )  # fmt: skip
    (carpeta / "sal").mkdir()
    for nombre, cuerpo in rehace.archivos(hecho).items():
        (carpeta / "sal" / nombre).write_bytes(cuerpo)
    return hecho
