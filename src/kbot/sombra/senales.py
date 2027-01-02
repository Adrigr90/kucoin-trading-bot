"""The rules of the portfolio (``02`` §12.9.2) over daily candles: what it wants to hold, and
nothing of what it holds. It is the arithmetic of the study, in binary floating point as there, and
SB1 compares the two.

Everything that is decided for a day comes out of the days before it. Each series is a list with one
place for each day, and None where there is no candle."""

from __future__ import annotations

import math
import statistics
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from functools import cached_property
from itertools import pairwise
from typing import Final

VENTANAS: Final = (5, 10, 20, 30, 60, 90, 150, 250, 360)
CUANTOS: Final = 20  # contracts in the list
HISTORIA: Final = 90  # candles that one needs to be in it
MEDIANA: Final = 30  # days of the money it trades
DIAS_VOL: Final = 90
MINIMO_VOL: Final = 60
VOL_A: Final = 0.25
TOPE_A: Final = 2.0
MINIMO_C: Final = 12
LADO_C: Final = 4
PARTE_C: Final = 0.125
OBJETIVO: Final = 0.04  # a year, of each piece on its own
MINIMO_MOVIDOS: Final = 45
BANDA: Final = 0.2
# The account of the study, which only measures how much each piece moves.
COSTE: Final = 0.0010
FINANCIACION: Final = 0.11
CASTIGO: Final = 0.10

Serie = Sequence[float | None]


@dataclass(frozen=True, slots=True)
class Dia:
    abre: float
    cierra: float
    volumen: float


@dataclass(frozen=True)
class Semana:
    """What is decided on a Monday: the contracts of C and the size of each piece."""

    compra: tuple[str, ...]
    vende: tuple[str, ...]
    ka: float
    kc: float


def dentro(cierres: Serie) -> list[int]:
    """In how many of the nine windows it is in, at the close of each day. Between the first close
    and the last one, a day without candle repeats the one before."""
    cuantas = [0] * len(cierres)
    hay = [i for i, c in enumerate(cierres) if c is not None]
    if len(hay) < 6:
        return cuantas
    desde, serie = hay[0], list[float]()
    for c in cierres[desde : hay[-1] + 1]:
        serie.append(serie[-1] if c is None else c)
    for n in VENTANAS:
        esta, stop = False, 0.0
        mayores, menores = deque[int](), deque[int]()
        for i, c in enumerate(serie):
            while mayores and serie[mayores[-1]] <= c:
                mayores.pop()
            while menores and serie[menores[-1]] >= c:
                menores.pop()
            mayores.append(i)
            menores.append(i)
            if mayores[0] <= i - n:
                mayores.popleft()
            if menores[0] <= i - n:
                menores.popleft()
            if i < n - 1:
                continue
            mayor = serie[mayores[0]]
            medio = (mayor + serie[menores[0]]) / 2
            if esta:
                if c < stop:
                    esta = False
                else:
                    stop = max(stop, medio)
            elif c >= mayor:
                esta, stop = True, medio
            cuantas[desde + i] += esta
    return cuantas


def volatilidad(cierres: Serie) -> list[float | None]:
    """A year's, of the last ninety daily returns, if there are at least sixty."""
    log = [None if c is None else math.log(c) for c in cierres]
    r = [None, *(None if a is None or b is None else b - a for a, b in pairwise(log))]
    salida: list[float | None] = [None] * len(cierres)
    for t in range(DIAS_VOL, len(cierres)):
        w = [x for x in r[t - DIAS_VOL + 1 : t + 1] if x is not None]
        if len(w) >= MINIMO_VOL:
            media = math.fsum(w) / len(w)
            varianza = math.fsum((x - media) ** 2 for x in w) / len(w)
            salida[t] = math.sqrt(varianza) * math.sqrt(365)
    return salida


@dataclass(frozen=True)
class Panel:
    """The candles of every contract up to the day before the one that is decided. ``permitidos``
    says which ones could be traded for the list that is chosen on a day."""

    primero: date
    cuantos: int  # days
    velas: Mapping[str, Mapping[date, Dia]]
    permitidos: Callable[[date], frozenset[str]]

    @cached_property
    def dias(self) -> list[date]:
        return [self.primero + timedelta(days=i) for i in range(self.cuantos)]

    @cached_property
    def pares(self) -> list[str]:
        return sorted(self.velas)

    def _serie(self, campo: Callable[[Dia], float]) -> dict[str, list[float | None]]:
        return {
            par: [None if (v := velas.get(d)) is None else campo(v) for d in self.dias]
            for par, velas in self.velas.items()
        }

    @cached_property
    def abre(self) -> dict[str, list[float | None]]:
        return self._serie(lambda v: v.abre)

    @cached_property
    def cierra(self) -> dict[str, list[float | None]]:
        return self._serie(lambda v: v.cierra)

    @cached_property
    def dinero(self) -> dict[str, list[float | None]]:
        return self._serie(lambda v: v.volumen * v.cierra)

    @cached_property
    def vol(self) -> dict[str, list[float | None]]:
        return {par: volatilidad(c) for par, c in self.cierra.items()}

    @cached_property
    def dentro(self) -> dict[str, list[int]]:
        return {par: dentro(c) for par, c in self.cierra.items()}

    def _elige(self, t: int) -> frozenset[str]:
        """The list of the day number ``t``, with the days before it."""
        dia = self.primero + timedelta(days=t)
        puntos = []
        for par in sorted(self.permitidos(dia) & self.velas.keys()):
            cierra = self.cierra[par]
            if cierra[t - 1] is None or sum(c is not None for c in cierra[:t]) < HISTORIA:
                continue
            dinero = statistics.median(x or 0.0 for x in self.dinero[par][max(0, t - MEDIANA) : t])
            if dinero > 0:
                puntos.append((-dinero, par))
        return frozenset(par for _, par in sorted(puntos)[:CUANTOS])

    @cached_property
    def listas(self) -> list[frozenset[str]]:
        """That of each day, and that of the one that comes after the last candle."""
        salida, ahora = [frozenset[str]()], frozenset[str]()
        for t in range(1, self.cuantos + 1):
            if (self.primero + timedelta(days=t)).day == 1 or t == MEDIANA + 1:
                ahora = self._elige(t)
            salida.append(ahora)
        return salida

    def pesos(self, t: int) -> dict[str, float]:
        """Those of A with the close of the day number ``t``, which are for the next one."""
        salida = {}
        for par in sorted(self.listas[t]):
            vol, n = self.vol[par][t], self.dentro[par][t]
            if vol is not None and n:
                factor = min(VOL_A / vol, TOPE_A) if vol else TOPE_A
                salida[par] = n / len(VENTANAS) * factor / CUANTOS
        return salida

    def piernas(self, t: int, *, se_abre: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Those of C for the day number ``t``: the quiet ones and the nervous ones. In the past it
        also asks for the opening of that day, as the study does."""
        quedan = []
        for par in sorted(self.listas[t]):
            cierra, vol = self.cierra[par], self.vol[par][t - 1]
            if t < 8 or cierra[t - 1] is None or cierra[t - 8] is None or vol is None:
                continue
            if not se_abre or self.abre[par][t] is not None:
                quedan.append((vol, par))
        if len(quedan) < MINIMO_C:
            return (), ()
        orden = [par for _, par in sorted(quedan)]
        return tuple(orden[:LADO_C]), tuple(orden[-LADO_C:])

    def _sola_a(self) -> list[float]:
        """A on its own, with the costs of the study: what one dollar is at each close."""
        caja, q, ultimo = 1.0, dict[str, float](), dict[str, float]()
        curva = [1.0]
        for t in range(1, self.cuantos):
            abre = {par: o for par in self.pares if (o := self.abre[par][t]) is not None}
            for par in [par for par in q if par not in abre]:
                caja += q.pop(par) * ultimo[par] * (1 - CASTIGO - COSTE)
            valor = caja + math.fsum(n * abre[par] for par, n in q.items())
            pesos = {par: w for par, w in self.pesos(t - 1).items() if par in abre}
            suma = math.fsum(pesos.values())
            for par in sorted(pesos.keys() | q.keys()):
                peso = pesos.get(par, 0.0) / max(suma, 1.0)
                tiene = q.get(par, 0.0) * abre[par] / valor
                if (tiene > 0) if peso == 0 else abs(peso - tiene) > BANDA * peso:
                    compra = (peso - tiene) * valor
                    caja -= compra + abs(compra) * COSTE
                    q[par] = q.get(par, 0.0) + compra / abre[par]
                    if peso == 0:
                        del q[par]
            for par in self.pares:
                if (c := self.cierra[par][t]) is not None:
                    ultimo[par] = c
            tiene = math.fsum(n * ultimo[par] for par, n in q.items())
            caja -= tiene * FINANCIACION / 365
            curva.append(caja + tiene)
        return curva

    def _sola_c(self) -> list[float]:
        """C on its own, in the same way. What is not traded any more is punished first."""
        caja, q = 1.0, dict[str, float]()
        curva = [1.0] * min(MEDIANA + 1, self.cuantos)
        for t in range(MEDIANA + 1, self.cuantos):
            abre = {par: o for par in self.pares if (o := self.abre[par][t]) is not None}
            for par in [par for par in q if par not in abre]:
                caja -= abs(q.pop(par) * _hay(self.cierra[par][t - 1])) * (CASTIGO + COSTE)
            caja += math.fsum(n * (abre[p] - _hay(self.cierra[p][t - 1])) for p, n in q.items())
            if self.dias[t].weekday() == 0:
                compra, vende = self.piernas(t, se_abre=True)
                nuevo = {par: PARTE_C * caja / abre[par] for par in compra}
                nuevo |= {par: -PARTE_C * caja / abre[par] for par in vende}
                cambia = (abs(nuevo.get(p, 0.0) - q.get(p, 0.0)) * abre[p] for p in {*q, *nuevo})
                caja -= math.fsum(cambia) * COSTE
                q = nuevo
            caja += math.fsum(n * (_hay(self.cierra[par][t]) - abre[par]) for par, n in q.items())
            largos = math.fsum(max(n, 0.0) * abre[par] for par, n in q.items())
            caja -= largos * FINANCIACION / 365
            curva.append(caja)
        return curva

    def _tamano(self, curva: Sequence[float]) -> float:
        """Less, the more that piece has moved in the last ninety days."""
        r = [b / a - 1 for a, b in pairwise(curva[-DIAS_VOL - 1 :])]
        if len(r) < DIAS_VOL or sum(x != 0 for x in r) < MINIMO_MOVIDOS:
            return 0.0
        return min(OBJETIVO / (statistics.stdev(r) * 365**0.5 or 1.0), 1.0)

    def del_dia(self) -> dict[str, float]:
        """The weights of A for the day after the last candle, shared out if they pass one."""
        pesos = self.pesos(self.cuantos - 1)
        suma = math.fsum(pesos.values())
        return {par: w / max(suma, 1.0) for par, w in pesos.items()}

    def de_la_semana(self) -> Semana:
        """What is decided for the day after the last candle, if it is a Monday."""
        compra, vende = self.piernas(self.cuantos, se_abre=False)
        return Semana(compra, vende, self._tamano(self._sola_a()), self._tamano(self._sola_c()))


def _hay(x: float | None) -> float:
    """A candle has its opening and its close: where there is one, there is the other."""
    if x is None:
        raise ValueError("falta un cierre")
    return x
