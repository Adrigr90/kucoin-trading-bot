"""A world, what the reader would have decided on it, and who follows both."""

from __future__ import annotations

import copy
import gzip
import json
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from kbot.sombra.cuenta import CONTEXTO
from kbot.sombra.decisiones import FUENTE, Decisiones, Lectura, Semana
from kbot.sombra.decisiones import escribe as en_bytes
from kbot.sombra.sigue import Declarado, Seguidor, a_las, minutos_de
from kbot.sombra.toma import hora_de, tomas
from tests.unit.sombra.apoyo import DIA, HORA, MINUTO, Mundo, escribe

D = Decimal
ARRANQUE = date(2027, 1, 18)
MARZO, JUNIO = date(2027, 3, 26), date(2027, 6, 25)
SEPTIEMBRE, DICIEMBRE = date(2027, 9, 24), date(2027, 12, 31)
VERSION = "v0.5.0-sombra"


class Marcha:
    def __init__(self, raiz: Path, arranque: date = ARRANQUE):
        self.m, self.arranque = Mundo(raiz), arranque
        self.dias: dict[date, Any] = {}
        self.semanas: dict[date, Semana] = {}

    def monedas(self, xbt: Any = 50000, eth: Any = 2500, prima: Any = 1, vencen=(MARZO, JUNIO)):
        """Bitcoin and ether, with their quarters, that pay ``prima`` times what spot asks."""
        for moneda, precio in (("XBT", xbt), ("ETH", eth)):
            self.m.perpetuo(f"PF_{moneda}USD", precio)
            for vence in vencen:
                self.m.trimestral(moneda, vence, D(str(precio)) * D(str(prima)))
            self.m.contado(moneda, precio)

    def velas(self, simbolo: str, dia: date, cuantos: int = 3, precio: Any = None) -> None:
        """Those of the days before one, and that of the day itself."""
        precio = self.m.tickers[simbolo]["markPrice"] if precio is None else precio
        for i in range(cuantos + 1):
            self.m.velas[simbolo][dia - i * DIA] = (precio, precio, 1000)

    def horas(self, dia: date, *cuales: int) -> None:
        for h in cuales or range(24):
            self.m.horaria(a_las(dia) + h * HORA)
            if h == 8:
                self.m.horaria(a_las(dia, 8, 20))

    def diaria(self, dia: date, pesos=None, compra=(), vende=(), ka="1", kc="1", **mas) -> Any:
        """The daily toma, and what the reader decides with it."""
        for s in self.m.velas:
            if s in self.m.tickers and dia not in self.m.velas[s]:
                self.velas(s, dia, 1)
        linea = self.m.diaria(dia, **mas)
        lunes = dia - timedelta(days=dia.weekday())
        if dia >= self.arranque:
            compra, vende = tuple(sorted(compra)), tuple(sorted(vende))
            suya = Semana(linea["sha256"], compra, vende, D(ka), D(kc))
            self.semanas.setdefault(lunes, suya)
            self.dias[dia] = (linea["sha256"], {s: D(str(w)) for s, w in (pesos or {}).items()})
        return linea

    def antes(self) -> None:
        """What is known when it starts: the contracts and their steps."""
        self.diaria(self.arranque - DIA)
        self.horas(self.arranque - DIA, 21, 22, 23)

    def decide(self, raiz: Path, version: str = VERSION) -> list[dict[str, Any]]:
        """What the reader would have left: a file for each day."""
        lineas = []
        for dia, suyo in sorted(self.dias.items()):
            lunes = dia - timedelta(days=dia.weekday())
            suya = self.semanas[lunes]
            de_la_semana = {lunes: suya} if suya.toma == suyo[0] else {}
            lectura = Lectura(version, a_las(dia, 0, 15), date(2022, 1, 1), dia - DIA, 9, "0" * 64)
            cuerpo = en_bytes(lectura, Decisiones({dia: suyo}, de_la_semana))
            lineas.append(escribe(raiz, FUENTE, lectura.cuando, cuerpo))
        return lineas

    def sigue(self, hasta=None, declarado: Declarado | None = None) -> Seguidor:
        with localcontext(CONTEXTO):
            s = Seguidor(
                self.arranque, Decisiones(self.dias, self.semanas),
                minutos_de(self.m.raiz, hasta), declarado,
            )  # fmt: skip
            for toma in tomas(self.m.raiz, hasta=hasta):
                s.mira(toma)
            s.acaba(hasta)
        return s

    def minutos(self, moneda: str, dia: date, precio: Any, ancho: Any = 0) -> None:
        """The index, a minute after another from 07:25 to 08:04."""
        precio, ancho = D(str(precio)), D(str(ancho))
        for i in range(40):
            self.m.minutos.setdefault(moneda, {})[a_las(dia, 7, 25) + i * MINUTO] = (
                precio - ancho, precio + ancho,
            )  # fmt: skip

    def copia(
        self,
        raiz: Path,
        cambia: Callable[[str, datetime, str, Any], Any] = lambda clase, de, url, dicho: dicho,
        falta: Callable[[str, datetime], bool] = lambda clase, de: False,
    ) -> Marcha:
        """The same days, without some of the tomas, or with other answers: None is one that
        failed. The reader decides the same; the week, with the first toma that it has."""
        otra = Marcha(raiz, self.arranque)
        otra.m.__dict__ |= copy.deepcopy(self.m.__dict__) | {"raiz": raiz, "tomas": []}
        huellas = {}
        for linea in self.m.tomas:
            empezada = datetime.fromisoformat(linea["empezada"])
            clase, de = linea["fuente"], hora_de(linea["fuente"], empezada)
            if de is None or falta(clase, de):
                continue
            ruta = self.m.raiz / f"{empezada:%Y-%m-%d}" / linea["archivo"]
            primera, *medio, fin = map(json.loads, gzip.decompress(ruta.read_bytes()).splitlines())
            for x in medio:
                dicho = cambia(clase, de, x["url"], json.loads(x["cuerpo"]))
                x |= {"codigo": 500} if dicho is None else {"cuerpo": json.dumps(dicho)}
            cuerpo = b"".join((json.dumps(x) + "\n").encode() for x in (primera, *medio, fin))
            otra.m.tomas.append(escribe(raiz, clase, empezada, cuerpo))
            huellas[linea["sha256"]] = otra.m.tomas[-1]["sha256"]
        for dia, (huella, pesos) in sorted(self.dias.items()):
            if huella in huellas:
                lunes = dia - timedelta(days=dia.weekday())
                suya = self.semanas[lunes]
                otra.dias[dia] = (huellas[huella], pesos)
                otra.semanas.setdefault(
                    lunes, Semana(huellas[huella], suya.compra, suya.vende, suya.ka, suya.kc)
                )
        return otra


def libro_de(c, que: str) -> list[dict[str, Any]]:
    return [x for x in c.libro if x["que"] == que]
