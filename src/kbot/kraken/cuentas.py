"""What Kraken would have charged and liquidated in a simulated life (02 §7.12.4 and §7.12.5; KS2
and KS8), without I/O and with exact fractions. It measures the model, and changes nothing booked.

- **The funding (KS2).** The model charges the whole hour to whoever holds the position at its
  start, with the relative rate and the mark. Kraken accrues the absolute rate for the time each
  contract was held. The difference of each hour is split in three, and the three add up to it: the
  quantity, the price and the roundings.
- **The liquidation (KS8).** Kraken's pages can be read in four ways: the maintenance over the
  entry price or over the mark, and the funding inside the isolated margin or in the wallet. For
  each one, the first instant at which the equity is not above the maintenance. A life is
  ``discutible`` if one of them and the model do not agree, and ``sin medir`` if something needed
  to know it is missing.

The instants are whole nanoseconds since 1970, and a crossing between two of them is a fraction: it
is never rounded.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from itertools import pairwise
from typing import Final

HORA: Final = 3_600 * 10**9
MINUTO: Final = 60 * 10**9
CERO: Final = Fraction(0)
FALTA_TASA: Final = "falta la tasa absoluta de una hora"


class CuentasError(ValueError):
    """What was given is not a life."""


class SinMedir(Exception):
    """Something needed to measure the life is missing: the reason, as the report says it."""


# --- the funding (KS2) ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tasa:
    """The rate of the hour that starts at ``hora``: the absolute one, USD per coin and hour."""

    hora: int
    relativa: Decimal
    absoluta: Decimal


@dataclass(frozen=True, slots=True)
class Cobro:
    """What the model booked at the start of an hour: ``pagado`` > 0 is paid by the position."""

    hora: int
    contratos: int  # those open when it was booked
    tasa: Decimal
    mark: Decimal
    pagado: Decimal


@dataclass(frozen=True, slots=True)
class Cambio:
    """The contracts open from an instant on."""

    instante: int
    contratos: int


@dataclass(frozen=True, slots=True)
class Hora:
    """An hour of a life. The three parts add up to ``diferencia``."""

    hora: int
    asentado: Fraction
    exacto: Fraction
    cantidad: Fraction
    precio: Fraction
    redondeo: Fraction

    @property
    def diferencia(self) -> Fraction:
        return self.asentado - self.exacto


@dataclass(frozen=True, slots=True)
class Financiacion:
    horas: tuple[Hora, ...]

    @property
    def diferencia(self) -> Fraction:
        """With its sign: payments of opposite sign cancel each other."""
        return sum((h.diferencia for h in self.horas), CERO)

    @property
    def absoluta(self) -> Fraction:
        """The sum of the absolute values, hour by hour: nothing cancels."""
        return sum((abs(h.diferencia) for h in self.horas), CERO)


def suelo_hora(instante: int) -> int:
    return instante - instante % HORA


def _cambios(cambios: Sequence[Cambio]) -> None:
    if len(cambios) < 2 or cambios[-1].contratos != 0:
        raise CuentasError("a life opens and closes")
    if any(b.instante < a.instante for a, b in pairwise(cambios)):
        raise CuentasError("the changes go in order")
    if any(c.contratos <= 0 for c in cambios[:-1]):
        raise CuentasError("nothing is open before the end")


def _tasa(tasas: Mapping[int, Tasa], hora: int) -> Tasa:
    found = tasas.get(hora)
    if found is None:
        raise SinMedir(FALTA_TASA)
    return found


def financiacion(
    direccion: int,
    multiplicador: Decimal,
    cambios: Sequence[Cambio],
    cobros: Iterable[Cobro],
    tasas: Mapping[int, Tasa],
) -> Financiacion:
    """Hour by hour, what was booked against what Kraken accrues. Of a closed life."""
    _cambios(cambios)
    x = direccion * Fraction(multiplicador)
    booked = {c.hora: c for c in cobros}
    first, last = cambios[0].instante, cambios[-1].instante
    hours = range(suelo_hora(first), last, HORA)
    if any(hour % HORA for hour in booked):
        raise SinMedir("un cobro fuera de su hora")
    if not booked.keys() <= {*hours, last}:
        raise CuentasError("a payment outside the life")
    found = []
    for hour in sorted({*hours, *booked}):
        rate, paid = _tasa(tasas, hour), booked.get(hour)
        if paid is not None and paid.tasa != rate.relativa:
            raise SinMedir("la tasa relativa de una hora no es la asentada")
        absolute = Fraction(rate.absoluta)
        held = CERO  # contracts, on average over the hour
        for now, following in pairwise(cambios):
            start = max(now.instante, hour)
            end = min(following.instante, hour + HORA)
            if end > start:
                held += now.contratos * Fraction(end - start, HORA)
        exact = x * absolute * held
        if paid is None:
            found.append(Hora(hour, CERO, exact, -exact, CERO, CERO))
            continue
        model = x * paid.contratos * Fraction(paid.tasa) * Fraction(paid.mark)
        found.append(
            Hora(
                hour,
                Fraction(paid.pagado),
                exact,
                x * absolute * (paid.contratos - held),
                model - x * absolute * paid.contratos,
                Fraction(paid.pagado) - model,
            )
        )
    return Financiacion(tuple(found))


# --- the liquidation (KS8) --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Estado:
    """The position from an instant on, as the ledger has it. ``margen`` is the isolated one of the
    model, with the funding it has booked; ``nocional``, what was paid for what is still open."""

    instante: int
    contratos: int
    nocional: Decimal
    margen: Decimal


@dataclass(frozen=True, slots=True)
class MarkVisto:
    instante: int
    valor: Decimal


@dataclass(frozen=True, slots=True)
class MinutoCiego:
    """A minute whose marks nobody vouches for, with the extremes of its official candle."""

    minuto: int
    vela: tuple[Decimal, Decimal] | None  # the lowest and the highest


@dataclass(frozen=True, slots=True)
class Escalon:
    """The bracket that rules the position, by its value in USD, and the largest maintenance of its
    table: what is asked at most wherever the value goes."""

    desde: Decimal
    hasta: Decimal
    mantenimiento: Decimal
    maximo: Decimal


@dataclass(frozen=True, slots=True)
class Vida:
    """One end of a life. ``estados`` has one for each entry, reduction and funding of the ledger,
    in its order, and the last one is closed. ``liquidada``: when the model liquidated it."""

    direccion: int
    multiplicador: Decimal
    estados: tuple[Estado, ...]
    marks: tuple[MarkVisto, ...]  # in order, from the last one before the entry
    ciegos: tuple[MinutoCiego, ...]
    tasas: Mapping[int, Tasa]
    escalon: Escalon
    r_mod: Decimal
    liquidada: int | None


class Lectura(Enum):
    """The maintenance over the entry price or over the mark; the funding, in the isolated margin or
    in the wallet."""

    ENTRADA_MARGEN = (False, True)
    ENTRADA_MONEDERO = (False, False)
    MARK_MARGEN = (True, True)
    MARK_MONEDERO = (True, False)

    @property
    def sobre_el_mark(self) -> bool:
        return bool(self.value[0])

    @property
    def en_el_margen(self) -> bool:
        return bool(self.value[1])


class Juicio(Enum):
    ACREDITADA = "acreditada"
    DISCUTIBLE = "discutible"
    SIN_MEDIR = "sin medir"


@dataclass(frozen=True, slots=True)
class Liquidaciones:
    """When each reading liquidates it, None if it does not, and what comes out of it."""

    juicio: Juicio
    instantes: Mapping[Lectura, Fraction | None]
    motivo: str = ""


@dataclass(frozen=True, slots=True)
class _Precio:
    """The mark between two instants: one value, or a range that nobody vouches for."""

    desde: int
    hasta: int
    bajo: Fraction
    alto: Fraction

    @property
    def cierto(self) -> bool:
        return self.bajo == self.alto


def _precios(vida: Vida, first: int, last: int) -> list[_Precio]:
    """The mark from the entry to the end, with no hole. A blind minute has the range of its
    candle, and so does what goes from its end to the next mark: until then, the last price is one
    of that minute that nobody saw."""
    blind = {m.minuto: m for m in vida.ciegos}
    marks = vida.marks
    if any(b.instante < a.instante for a, b in pairwise(marks)):
        raise CuentasError("the marks go in order")
    minutes = range(first - first % MINUTO, last + 1, MINUTO)
    edges = {first, last, *(m.instante for m in marks if first < m.instante < last)}
    for minute in minutes:
        if minute in blind:
            edges |= {e for e in (minute, minute + MINUTO) if first < e < last}
    ordered = [*sorted(edges), last]  # and the end itself: a mark of that instant counts
    found: list[_Precio] = []
    at = 0
    known: _Precio | None = None  # the last price, or the range it is in
    for mark in marks:
        if mark.instante > first:
            break
        known, at = _Precio(first, first, Fraction(mark.valor), Fraction(mark.valor)), at + 1
    # an entry with a blind minute after its last mark does not know it either
    since = marks[at - 1].instante - marks[at - 1].instante % MINUTO if at else 0
    if missed := [m for m in blind if since <= m <= first]:
        known = _rango(blind[max(missed)])
    for start, end in pairwise(ordered):
        while at < len(marks) and marks[at].instante <= start:
            value = Fraction(marks[at].valor)
            known, at = _Precio(start, end, value, value), at + 1
        hole = blind.get(start - start % MINUTO)
        if hole is not None:
            known = _rango(hole)
        if known is None:
            raise SinMedir("no hay mark al abrir")
        found.append(_Precio(start, end, known.bajo, known.alto))
    return found


def _rango(ciego: MinutoCiego) -> _Precio:
    if ciego.vela is None:
        raise SinMedir("un minuto sin marks y sin su vela")
    low, high = ciego.vela
    return _Precio(ciego.minuto, ciego.minuto + MINUTO, Fraction(low), Fraction(high))


@dataclass(frozen=True, slots=True)
class _Cuenta:
    """The position within an interval, for the four readings: ``devengo`` is the accrued funding at
    its start, and ``ritmo`` what it adds in a nanosecond."""

    direccion: int
    monedas: Fraction
    nocional: Fraction
    devengo: Fraction
    ritmo: Fraction

    def holgura(self, lectura: Lectura, mmr: Fraction, price: Fraction, elapsed: int) -> Fraction:
        """The equity minus the maintenance: a straight line in the time and in the price."""
        value = self.monedas * price
        equity = self.nocional + self.direccion * (value - self.nocional)
        if lectura.en_el_margen:
            equity -= self.devengo + self.ritmo * elapsed
        return equity - mmr * (value if lectura.sobre_el_mark else self.nocional)


def _del_modelo(vida: Vida, estado: Estado, price: Fraction) -> Fraction:
    value = estado.contratos * Fraction(vida.multiplicador) * price
    equity = Fraction(estado.margen) + vida.direccion * (value - Fraction(estado.nocional))
    return equity - value * Fraction(vida.r_mod)


def _cruza(a: Fraction, b: Fraction, start: int, end: int) -> Fraction | None:
    """The first instant at which a line that goes from ``a`` to ``b`` is not above zero."""
    if a <= 0:
        return Fraction(start)
    if b <= 0:
        return start + (end - start) * a / (a - b)
    return None


def _recorre(vida: Vida, mmr: Fraction) -> tuple[dict[Lectura, Fraction | None], bool, str | None]:
    """When each reading liquidates, whether the value left its bracket before, and why it cannot be
    known, if it cannot. It stops where the first of these things settles the life."""
    states = vida.estados
    first, last = states[0].instante, states[-1].instante
    multiplier = Fraction(vida.multiplicador)
    prices = _precios(vida, first, last)
    hours = {h for h in range(suelo_hora(first) + HORA, last + 1, HORA) if first < h}
    cuts = sorted({*hours, *(s.instante for s in states), *(e for p in prices for e in
                   (p.desde, p.hasta))})  # fmt: skip
    found: dict[Lectura, Fraction | None] = dict.fromkeys(Lectura)
    left = False
    accrued = CERO  # paid by what is open, > 0
    current: Estado | None = None
    at_state = at_price = 0

    def look(state: Estado, price: _Precio, start: int, end: int, rate: Fraction) -> str | None:
        """The interval with one quantity, one rate and one price or range."""
        nonlocal left
        coins = state.contratos * multiplier
        speed = vida.direccion * rate * coins / HORA
        account = _Cuenta(vida.direccion, coins, Fraction(state.nocional), accrued, speed)
        values = (price.bajo, price.alto)
        left |= any(not vida.escalon.desde <= coins * p <= vida.escalon.hasta for p in values)
        for reading in Lectura:
            if found[reading] is not None:
                continue
            if price.cierto:
                a, b = (account.holgura(reading, mmr, price.bajo, t) for t in (0, end - start))
                found[reading] = _cruza(a, b, start, end)
            elif any(
                account.holgura(reading, mmr, p, t) <= 0 for p in values for t in (0, end - start)
            ):
                return "un minuto sin marks en el que pudo liquidarse"
        if not price.cierto and any(_del_modelo(vida, state, p) <= 0 for p in values):
            return "un minuto sin marks en el que pudo liquidarse"
        return None

    for start, end in pairwise([*cuts, cuts[-1]]):
        while at_price + 1 < len(prices) and prices[at_price].hasta <= start:
            at_price += 1
        price = prices[at_price]
        hour = suelo_hora(start)
        rate = Fraction(_tasa(vida.tasas, hour).absoluta) if start < last else CERO
        # the rate and the mark first, with what was open before; and then each change
        if current is not None and (why := look(current, price, start, start, CERO)):
            return found, left, why
        while at_state < len(states) and states[at_state].instante == start:
            before, current = current, states[at_state]
            at_state += 1
            if before is not None and current.contratos < before.contratos:
                accrued *= Fraction(current.contratos, before.contratos)
            if current.contratos and (why := look(current, price, start, start, CERO)):
                return found, left, why
        if current is None or not current.contratos:
            break
        if (why := look(current, price, start, end, rate)) is not None:
            return found, left, why
        accrued += vida.direccion * rate * current.contratos * multiplier * (end - start) / HORA
        if all(at is not None for at in found.values()):
            break
    return found, left, None


def _valida(vida: Vida) -> None:
    states = vida.estados
    if len(states) < 2 or states[-1].contratos != 0 or states[0].contratos <= 0:
        raise CuentasError("a life opens and closes")
    if any(b.instante < a.instante for a, b in pairwise(states)):
        raise CuentasError("the states go in order")
    if any(s.contratos <= 0 for s in states[:-1]):
        raise CuentasError("nothing is open before the end")
    if vida.liquidada is not None and vida.liquidada != states[-1].instante:
        raise CuentasError("a liquidation is the end of the life")


def liquidaciones(vida: Vida) -> Liquidaciones:
    """What each reading of Kraken's rule says of an end of a life, against the model."""
    _valida(vida)
    nobody: dict[Lectura, Fraction | None] = dict.fromkeys(Lectura)
    try:
        found, left, why = _recorre(vida, Fraction(vida.escalon.mantenimiento))
        if left:  # another maintenance may rule: only what no maintenance of the table liquidates
            most, _, blind = _recorre(vida, Fraction(vida.escalon.maximo))
            if blind is not None or vida.liquidada is not None or most != nobody:
                raise SinMedir("el valor sale de su tramo de mantenimiento")
            return Liquidaciones(Juicio.ACREDITADA, nobody)
    except SinMedir as missing:
        return Liquidaciones(Juicio.SIN_MEDIR, nobody, str(missing))
    model = None if vida.liquidada is None else Fraction(vida.liquidada)
    apart = [r.name.lower() for r, at in found.items() if at is not None and at != model]
    if why is None:
        apart = [r.name.lower() for r, at in found.items() if at != model]
    if apart:
        return Liquidaciones(Juicio.DISCUTIBLE, found, ", ".join(apart))
    if why is not None:
        return Liquidaciones(Juicio.SIN_MEDIR, found, why)
    return Liquidaciones(Juicio.ACREDITADA, found)


__all__ = [
    "FALTA_TASA",
    "HORA",
    "MINUTO",
    "Cambio",
    "Cobro",
    "CuentasError",
    "Escalon",
    "Estado",
    "Financiacion",
    "Hora",
    "Juicio",
    "Lectura",
    "Liquidaciones",
    "MarkVisto",
    "MinutoCiego",
    "SinMedir",
    "Tasa",
    "Vida",
    "financiacion",
    "liquidaciones",
    "suelo_hora",
]
