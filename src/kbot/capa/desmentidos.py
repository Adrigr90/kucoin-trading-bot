"""What says otherwise of what a life supposes, while the life is not released (``02`` §7.6.6,
R20): the facts of ``market.object_results``, among what its cut has.

The step already uses the true datum and compares both lines (§7.2.12, point 7). Here is what it
keeps of it in the evidence and what it tells the owner: that a supposition failed, also when it
changes nothing. Of a mark within the interval that was supposed, or of a rate that is the declared
one, there is nothing to tell."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from kbot.capa.acreditados import creditos
from kbot.capa.alimento import Lectura
from kbot.capa.caso import Vida
from kbot.capa.repeticion import Alimento
from kbot.sim.resultado import Series, declaradas, sin_mark
from kbot.sim.ventanas import Minuto, minuto_mark
from kbot.sim.vivo import Paso


@dataclass(frozen=True, slots=True)
class Llegado:
    """The true datum of a minute or of a T_k that was settled, or looked at, without it."""

    supuesto: str
    instante: datetime
    valor: Decimal | None  # what came; None for a trade in a minute that had none
    confirma: bool
    usado: Decimal | None = None  # what a T_k was settled with

    def dicho(self) -> dict[str, Any]:
        return {
            "supuesto": self.supuesto,
            "instante": self.instante.isoformat(),
            "usado": self.usado,
            "valor": self.valor,
            "confirma": self.confirma,
        }


def _minuto(at: datetime) -> datetime:
    return at.replace(second=0, microsecond=0)


def por_index(series: Series) -> dict[datetime, tuple[Decimal, Decimal]]:
    """The minutes without an S1 candle of the mark that have that of the index, each with where
    its marks are supposed (§7.6.5)."""
    return {
        m: s.index.intervalo()
        for m, s in series.mark.items()
        if s.index is not None and minuto_mark(s) is not Minuto.CUMPLE
    }


def llegados(paso: Paso, alimento: Alimento) -> tuple[Llegado, ...]:
    """Of each T_k settled with a supposed mark or with a declared rate, the true one, once it
    came. Of several marks of one T_k, one that is out of the interval is what counts."""
    out = []
    around = {s.t_k: s for s in alimento.mercado.sin_mark}
    for t_k, used in sorted(sin_mark(paso.linea).items()):
        came = [value for tau, value in alimento.vistos if tau == t_k]
        low, high = around[t_k].intervalo()
        outside = [value for value in came if not low <= value <= high]
        if came:
            value = (outside or came)[0]
            out.append(Llegado("index_5", t_k, value, not outside, used))
    rates = {f.t_k: f.tasa for f in alimento.mercado.funding}
    for t_k, used in sorted(declaradas(paso.linea).items()):
        if t_k in rates:
            out.append(Llegado("tasa", t_k, rates[t_k], rates[t_k] == used, used))
    return tuple(out)


def _dentro(paso: Paso, hasta: datetime) -> tuple[datetime, datetime]:
    """The first minute of the life and the last: that of its end, if nothing of it goes on."""
    lines = (paso.linea, *(m.linea for m in paso.mundos.todos))
    booked = [line.asentados for line in lines if line.asentados]
    ended = all(line.posicion.cerrada for line in lines)
    last = max(a[-1].t_eco for a in booked) if ended else hasta
    return _minuto(paso.linea.asentados[0].t_eco), _minuto(last)


def _de_minutos(
    lectura: Lectura, vida: Vida, alimento: Alimento, series: Series, paso: Paso
) -> Iterator[Llegado]:
    first, last = _dentro(paso, lectura.given["hasta"])
    for x in creditos(lectura, first, last, vida.caso.posicion.id):
        if x.desmentido is not None:
            kind = "minuto_vacio" if x.declarado else "lista_sin_saltos"
            yield Llegado(kind, x.minuto, None, False)
    supposed = por_index(series)
    told: set[datetime] = set()
    for tau, value in alimento.vistos:
        minute = _minuto(tau)
        if minute not in supposed or minute in told or not first <= minute <= last:
            continue
        low, high = supposed[minute]
        if not low <= value <= high:
            told.add(minute)
            yield Llegado("index_25", minute, value, False)


def desmentidos(
    lectura: Lectura, vida: Vida, alimento: Alimento, series: Series, paso: Paso
) -> tuple[Llegado, ...]:
    """What the cut contradicts of all that the life supposes, or that its owner declared."""
    if not paso.linea.asentados:
        return ()
    return (
        *(x for x in llegados(paso, alimento) if not x.confirma),
        *_de_minutos(lectura, vida, alimento, series, paso),
    )


__all__ = ["Llegado", "desmentidos", "llegados", "por_index"]
