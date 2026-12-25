"""A model of what the base refuses of what the engine books (``0009``, 02 §7.5.5 and §7.2.12,
point 10), written from the text over the parts of each group (``Asentado.partes``): rule S41."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta

from kbot.sim.motor import Asentado, Mercado, Parte, Plan, Simulacion
from kbot.sim.posicion import Cancelacion, FundingTk, Limitada, MarkLiquidacion, SalidaMercado
from kbot.sim.tiempos import Tiempos
from tests.unit.sim.azar import Q, floor

Ejecucion = (SalidaMercado, Limitada, MarkLiquidacion)


def actua(s: Simulacion, plan: Plan, lam: timedelta) -> datetime | None:
    """When the order of the exit acts: the decision of the stop, or of the consumed exit, + λ."""
    if s.salida is not None:
        return next(x.t_d for x in plan.salidas if x.id == s.salida) + lam
    return s.disparo.instante + Q + lam if s.disparo is not None else None


def _no_despues(a: datetime, b: datetime, delta: timedelta) -> bool:
    """``a`` is not known to come before ``b`` (``trading.compete``)."""
    return floor(a + delta) >= floor(b - delta)


def _cadena(p: Parte) -> str | None:
    """The chain of what has a known order between them: the fundings, and what an order sells."""
    if isinstance(p.suceso, FundingTk):
        return "funding"
    if isinstance(p.suceso, (SalidaMercado, Limitada)) and p.efecto:
        return p.suceso.orden
    return None


class Base:
    """What the base holds of a position. ``mal`` gets each refusal: its name and its data."""

    def __init__(
        self,
        market: Mercado,
        plan: Plan,
        tiempos: Tiempos,
        spot: bool,
        mal: Callable[..., None],
    ) -> None:
        self.tks = sorted({*market.tks, *(f.t_k for f in market.funding)})
        self.tasas = {f.t_k: f.tasa for f in market.funding}
        self.tiempos, self.spot, self.mal = tiempos, spot, mal
        self.hasta = plan.t_d + tiempos.lam  # the fundings are paid up to here
        self.lotes: list[datetime] = []
        self.cobros: list[datetime] = []
        self.intentos: Counter[str] = Counter()

    def asienta(self, a: Asentado, abierto: object, cancela: datetime | None) -> str:
        """One group: ``abierto``, what was open before it; ``cancela``, when its exit acts."""
        partes, delta = a.partes, self.tiempos.delta
        if not any(p.efecto for p in partes):
            return "nada"
        if max(max(p.suceso.instante, p.t_lib) for p in partes) + self.tiempos.c != a.t_con:
            self.mal("cronologia: t_con", a.suceso)
        if len(partes) > 1:
            self._unida(partes, delta, a.suceso)
            self._causal(partes, a.suceso)
            self._calendario(partes, delta, a.suceso)
        else:
            self._suelto(partes[0], delta)
        self._sucesos(partes, abierto, cancela, delta)
        return "componente" if len(partes) > 1 else "suelto"

    def _unida(self, partes: tuple[Parte, ...], delta: timedelta, name: str) -> None:
        """Its order is one that nothing forbids, and what is not in a chain joins it all."""
        at, n = [p.suceso.instante for p in partes], len(partes)
        cadena = [_cadena(p) for p in partes]
        for i in range(n):
            for j in range(i + 1, n):
                misma = cadena[i] is not None and cadena[i] == cadena[j]
                if at[j] < at[i] and (misma or not _no_despues(at[j], at[i], delta)):
                    self.mal("rama: orden", name, partes[i].suceso.id, partes[j].suceso.id)
        joined, pending = {0}, [0]
        while pending:
            i = pending.pop()
            for j in set(range(n)) - joined:
                misma = cadena[i] is not None and cadena[i] == cadena[j]
                if not misma and _no_despues(min(at[i], at[j]), max(at[i], at[j]), delta):
                    joined.add(j)
                    pending.append(j)
        if len(joined) != n:
            self.mal("rama: no están unidos", name)

    def _causal(self, partes: tuple[Parte, ...], name: str) -> None:
        """What a decision had seen goes before what it does, and a cancellation before a later
        attempt (``trading.breaks_cause``)."""
        for i, mine in enumerate(partes):
            acts = mine.suceso
            if not isinstance(acts, (SalidaMercado, Cancelacion)):
                continue
            decided = acts.instante - self.tiempos.lam
            for p in partes[i + 1 :]:
                # A T_k without an effect may still lack its rate: its release says nothing.
                sees = isinstance(p.suceso, (MarkLiquidacion, Limitada)) or (
                    isinstance(p.suceso, FundingTk) and p.efecto
                )
                if sees and p.t_lib <= decided:
                    self.mal("rama: visto", name, acts.id, p.suceso.id)
                if (
                    isinstance(acts, SalidaMercado)
                    and isinstance(p.suceso, Cancelacion)
                    and p.suceso.instante < acts.instante
                ):
                    self.mal("rama: cancelacion", name, acts.id)

    def _calendario(self, partes: tuple[Parte, ...], delta: timedelta, name: str) -> None:
        """Every T_k due by its latest release that competes with an execution is in it."""
        dentro = {p.suceso.instante for p in partes if isinstance(p.suceso, FundingTk)}
        ejecuta = [
            p.suceso.instante
            for p in partes
            if isinstance(p.suceso, (SalidaMercado, Limitada))
            or (isinstance(p.suceso, MarkLiquidacion) and p.efecto)
        ]
        released = max(p.t_lib for p in partes)
        for due in self.tks:
            falta = due not in dentro and self.tasas.get(due) != 0
            if (
                self.hasta < due <= released
                and falta
                and any(_no_despues(x, due, delta) for x in ejecuta)
            ):
                self.mal("calendario", name, due)

    def _suelto(self, p: Parte, delta: timedelta) -> None:
        """Not a rule of the base, which gets no delta for a lone lot: it is the engine's."""
        if isinstance(p.suceso, Ejecucion):
            for due in self.tks:
                if self.hasta < due <= p.t_lib and _no_despues(p.suceso.instante, due, delta):
                    self.mal("suelto: deja fuera un T_k que compite", p.suceso.id, due)

    def _sucesos(
        self,
        partes: tuple[Parte, ...],
        abierto: object,
        cancela: datetime | None,
        delta: timedelta,
    ) -> None:
        dentro: list[datetime] = []
        cobros = {p.suceso.instante for p in partes if isinstance(p.suceso, FundingTk)}
        cancelado, vacios = False, Counter()
        for p in partes:
            s, eco, algo = p.suceso, p.suceso.instante, abierto != 0
            if isinstance(s, FundingTk):
                if p.efecto != algo:
                    self.mal("efecto: funding", s.id)
                if p.efecto:
                    self._cobro(s.id, eco)
            elif isinstance(s, Cancelacion):
                cancelado = True
                if cancela != eco:
                    self.mal("suceso: cancelacion", s.id)
            elif isinstance(s, SalidaMercado):
                n = 1 + self.intentos[s.orden] + vacios[s.orden]
                if not s.id.endswith(f":{n}"):
                    self.mal("suceso: intento", s.id, n)
                if p.efecto != algo:
                    self.mal("efecto: intento", s.id)
                if cancela is None or eco < cancela:
                    self.mal("suceso: antes de actuar", s.id)
                (self.intentos if p.efecto else vacios)[s.orden] += 1
            elif isinstance(s, Limitada):
                antes = cancela is not None and not _no_despues(cancela, eco, delta)
                puede = algo and not cancelado and not antes
                # In Spot, what is left may be below the least that can be sold.
                if (p.efecto and not puede) or (puede and not p.efecto and not self.spot):
                    self.mal("efecto: cruce", s.id)
            if p.efecto and not isinstance(s, FundingTk):
                if any(self.hasta < t <= eco and t not in cobros for t in self.tks):
                    self.mal("funding_pendiente: lote", s.id)
                if any(t > eco and t not in dentro for t in (*self.lotes, *self.cobros)):
                    self.mal("cronologia: antes de lo asentado", s.id)
            if p.efecto:
                dentro.append(eco)
            abierto = p.abierto
        self.lotes += [
            p.suceso.instante for p in partes if p.efecto and not isinstance(p.suceso, FundingTk)
        ]

    def _cobro(self, name: str, eco: datetime) -> None:
        due = [t for t in self.tks if self.hasta < t <= eco]
        if due[:1] != [eco]:
            self.mal("orden_del_funding: no es el primero", name)
        if any(t >= eco for t in self.lotes):
            self.mal("orden_del_funding: lote posterior", name)
        self.hasta = eco
        self.cobros.append(eco)
