"""F2-V: the windows a position needs and the state of each minute in them (02 §7.2.7).

Each order, while active, needs the series that would show it acted, to prove it did not act
earlier (a discard window); each event set off by the market needs the series that shows it
(a crossing window). A minute outside every window does not count, even if it fails
(``no_aplica``).

The state of a minute of the last: ``cerrada_cruzada`` or ``cerrada_rest`` fulfil; a
``discrepante`` fulfils if the dimension used is equal in both versions, and otherwise its two
versions are alternatives; ``sin_operaciones_probable`` is never a certainty (F5E2-14): the
order could have acted with a trade not received, an alternative; ``hueco`` and
``sin_explicar`` (a candle still pending at its terminal) fail; one that the public list shows
without trades fulfils in any window (``acreditado``, §7.6.4). Of the mark, only the own candle of
an S1 minute fulfils; without it, in the window of the liquidation, the candle of the index can
discard it (§7.6.5). A minute with neither a closed candle nor its terminal state waits, and the
result cannot be classified yet.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Final

from kbot.core.decimal import accounting
from kbot.sim.clasificador import Criterio

MINUTE = timedelta(minutes=1)
# How far the mark of a minute without its candle is supposed from the index (``index_25``, §7.6.5)
INDEX_25: Final = Decimal("0.25")
# And that of a T_k without its mark, from the two minutes that touch it (``index_5``)
INDEX_5: Final = Decimal("0.05")


class VentanasError(ValueError):
    """A window or a minute the rules cannot evaluate."""


class Serie(StrEnum):
    LAST = "last"
    MARK = "mark"


class Dimension(StrEnum):
    MINIMO = "minimo"
    MAXIMO = "maximo"


class Uso(StrEnum):
    DESCARTE = "descarte"
    CRUCE = "cruce"
    MIRADA = "mirada"


class Minuto(StrEnum):
    CUMPLE = "cumple"
    ALTERNATIVA = "alternativa"
    FALLA = "falla"
    ESPERA = "espera"


@dataclass(frozen=True, slots=True)
class Ventana:
    """The minutes ``[desde, hasta]`` of a series and its dimension, and why it is needed."""

    serie: Serie
    dimension: Dimension | None  # None for the mark of a T_k: its value, not an extreme
    desde: datetime
    hasta: datetime
    uso: Uso
    motivo: str

    def __post_init__(self) -> None:
        if self.hasta < self.desde:
            raise VentanasError("a window ends after it starts")
        if self.serie is Serie.LAST and self.dimension is None:
            raise VentanasError("a window of the last uses its minimum or its maximum")

    def minutos(self) -> list[datetime]:
        first = _floor(self.desde)
        return [first + k * MINUTE for k in range((_floor(self.hasta) - first) // MINUTE + 1)]


def _floor(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def _against(direction: int, adverse: bool) -> Dimension:
    """The extreme that crosses a level below the price for a long (direction 1) when
    ``adverse``, and above it otherwise."""
    if direction not in (1, -1):
        raise VentanasError("a direction is 1 or -1")
    low = (direction == 1) == adverse
    return Dimension.MINIMO if low else Dimension.MAXIMO


def ventana_stop(direction: int, supervisado_desde: datetime, hasta: datetime) -> Ventana:
    """The discard window of a stop: the last, its minimum for a long, from its supervision."""
    return Ventana(
        Serie.LAST, _against(direction, True), supervisado_desde, hasta, Uso.DESCARTE, "stop"
    )


def ventana_mirada(direction: int, desde: datetime, hasta: datetime) -> Ventana:
    """The window of a stop set off by the last released when a level began (F5E2C-07): from
    that operation to that instant. Any other after it, even one that crosses nothing, would have
    kept it from triggering then."""
    return Ventana(Serie.LAST, _against(direction, True), desde, hasta, Uso.MIRADA, "stop")


def ventana_objetivo(direction: int, t_act: datetime, hasta: datetime) -> Ventana:
    """The discard window of a target: the last, its maximum for a long, from ``t_act``."""
    return Ventana(Serie.LAST, _against(direction, False), t_act, hasta, Uso.DESCARTE, "objetivo")


def ventana_liquidacion(direction: int, primera: datetime, hasta: datetime) -> Ventana:
    """The discard window of the liquidation (Futures): the mark, its minimum for a long,
    from the first execution."""
    return Ventana(
        Serie.MARK, _against(direction, True), primera, hasta, Uso.DESCARTE, "liquidacion"
    )


def ventana_cruce(
    serie: Serie, dimension: Dimension | None, minuto: datetime, motivo: str
) -> Ventana:
    """The crossing window of an event: the minute of its τ (of T_k for a funding)."""
    return Ventana(serie, dimension, minuto, minuto, Uso.CRUCE, motivo)


@dataclass(frozen=True, slots=True)
class MinutoLast:
    """What is known of a minute of the last: the state of its candle, its terminal state if
    it has one, and for a ``discrepante``, the extreme in each version. And what the check of its
    received operations against its candle leaves open (§7.3.13): nothing, or

    * ``pendiente``: it has not come, and the minute waits for it;
    * ``ausente``: it will not come any more, and nothing says that no operation is missing;
    * ``contradictoria``: two versions of one operation, and nothing says which is the true one.

    ``acreditado``: when the list that shows it without trades was recorded, while no trade of it is
    known (§7.6.4). Then nothing else counts. ``declarado``: the same, said by the owner (§7.6.6):
    it leaves the order as if there had been none, but nobody has shown it, so F2-V fails there."""

    estado: str | None
    terminal: str | None
    minimos: tuple[str | Decimal, str | Decimal] | None = None
    maximos: tuple[str | Decimal, str | Decimal] | None = None
    contraste: str | None = None
    acreditado: datetime | None = None
    declarado: datetime | None = None


def _precio(text: str | Decimal) -> Decimal:
    """An extreme of the last as an exact finite decimal; never a float."""
    if not isinstance(text, (str, Decimal)):
        raise VentanasError(f"an extreme is a decimal text, not {type(text).__name__}")
    try:
        value = Decimal(text)
    except InvalidOperation as error:
        raise VentanasError(f"not a decimal: {text!r}") from error
    if not value.is_finite():
        raise VentanasError(f"not a finite decimal: {text!r}")
    return value


_CONTRASTE = {
    "pendiente": Minuto.ESPERA,
    "ausente": Minuto.FALLA,
    "contradictoria": Minuto.ALTERNATIVA,  # and without a bound, if it reaches a level
}


def minuto_last(minuto: MinutoLast, dimension: Dimension) -> Minuto:
    if minuto.acreditado is not None or minuto.declarado is not None:
        return Minuto.CUMPLE
    if minuto.contraste is not None:
        if minuto.contraste not in _CONTRASTE:
            raise VentanasError(f"unknown check {minuto.contraste!r}")
        return _CONTRASTE[minuto.contraste]
    if minuto.estado in ("cerrada_rest", "cerrada_cruzada"):
        return Minuto.CUMPLE
    if minuto.estado == "discrepante":
        pair = minuto.minimos if dimension is Dimension.MINIMO else minuto.maximos
        if pair is None:
            raise VentanasError("a discrepant minute needs both versions of its extreme")
        # The same value in both versions, compared exactly: "1" and "1.00" are equal (F5E2A-06).
        return Minuto.CUMPLE if _precio(pair[0]) == _precio(pair[1]) else Minuto.ALTERNATIVA
    if minuto.terminal == "sin_operaciones_probable":
        return Minuto.ALTERNATIVA
    if minuto.terminal in ("hueco", "sin_explicar"):
        return Minuto.FALLA
    if minuto.terminal is not None and minuto.terminal != "datos":
        raise VentanasError(f"unknown terminal state {minuto.terminal!r}")
    return Minuto.ESPERA


def minuto_entero(minuto: MinutoLast) -> Minuto:
    """A minute of a look (F5E2C-07): only a closed candle, or its credit, says that no operation is
    missing. In a ``discrepante`` one there may be one more, whatever its extremes."""
    if minuto.estado == "discrepante" and minuto.contraste != "pendiente":
        return Minuto.FALLA
    state = minuto_last(minuto, Dimension.MINIMO)
    return Minuto.FALLA if state is Minuto.ALTERNATIVA else state


@dataclass(frozen=True, slots=True)
class VelaIndex:
    """The candle of the index of a minute, and when it was recorded."""

    bajo: Decimal
    alto: Decimal
    registrada: datetime

    def intervalo(self) -> tuple[Decimal, Decimal]:
        """Where ``index_25`` supposes every mark of the minute."""
        with accounting():  # exact, never in the caller's context
            return self.bajo * (1 - INDEX_25), self.alto * (1 + INDEX_25)


@dataclass(frozen=True, slots=True)
class MinutoMark:
    """The own candle of the mark: closed or not, and the flow state of its minute. And, without an
    S1 one, the candle of the index, that may still be to come (``index_espera``)."""

    cerrada_propia: bool
    flujo: str | None
    terminal: bool  # the minute will not change any more
    index: VelaIndex | None = None
    index_espera: bool = False


def minuto_mark(minuto: MinutoMark) -> Minuto:
    """A closed own candle does not change: S1 fulfils and anything else fails, because the
    mark is not recovered (§3.7). Without it, the minute fails at its terminal and waits
    before."""
    if minuto.cerrada_propia:
        return Minuto.CUMPLE if minuto.flujo == "S1" else Minuto.FALLA
    return Minuto.FALLA if minuto.terminal else Minuto.ESPERA


def minuto_liquidacion(
    minuto: MinutoMark, direccion: int, liquida: Callable[[Decimal], bool]
) -> Minuto:
    """A minute of the window of the liquidation (§7.6.5). Without an S1 candle of the mark, it
    fulfils if not even the adverse end of the index, 25 % worse, liquidates (``liquida``) what is
    open in the minute. The marks received are judged by themselves, one by one."""
    state = minuto_mark(minuto)
    if state is Minuto.CUMPLE:
        return state
    if minuto.index is None:
        return Minuto.ESPERA if minuto.index_espera else state
    bajo, alto = minuto.index.intervalo()
    return Minuto.FALLA if liquida(bajo if direccion == 1 else alto) else Minuto.CUMPLE


class SinClasificar(VentanasError):
    """A minute of a window still waits: the result stays provisional."""


def f2v(minutos: Iterable[Minuto], alternativas_con_rango: bool) -> Criterio:
    """F2-V from the minutes of the windows: a failure fails; an alternative is ``parcial`` if
    it and the settled branch have a result and the same residual state (the caller says so),
    and ``falla`` otherwise; no minute at all, ``no_aplica``."""
    seen = list(minutos)
    if not seen:
        return Criterio.NO_APLICA
    if Minuto.ESPERA in seen:  # classified only when every minute is settled (§7.2.7)
        raise SinClasificar("a minute of a window has neither its closed candle nor its terminal")
    if Minuto.FALLA in seen:
        return Criterio.FALLA
    if Minuto.ALTERNATIVA in seen:
        return Criterio.PARCIAL if alternativas_con_rango else Criterio.FALLA
    return Criterio.CUMPLE


__all__ = [
    "INDEX_5",
    "INDEX_25",
    "Dimension",
    "Minuto",
    "MinutoLast",
    "MinutoMark",
    "Serie",
    "SinClasificar",
    "Uso",
    "VelaIndex",
    "Ventana",
    "VentanasError",
    "f2v",
    "minuto_entero",
    "minuto_last",
    "minuto_liquidacion",
    "minuto_mark",
    "ventana_cruce",
    "ventana_liquidacion",
    "ventana_mirada",
    "ventana_objetivo",
    "ventana_stop",
]
