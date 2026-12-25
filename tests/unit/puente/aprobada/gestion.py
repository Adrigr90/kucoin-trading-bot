"""The management of a position the bridge opened (02 §7.4.6 and §7.4.7).

* **At the entry** (its ``t_con``): the target, from ``P_e`` (the mean of the whole entry
  lot), checked before the tick (``objetivo_pasado``), quantized once away from the entry,
  and checked again (``objetivo_no_representable``). The tick never moves an invalid level to
  make it executable. Without a valid target, the cause is a ``cierre``.
* **In each evaluation,** with the candles closed after the entry whose minutes all have a
  visible terminal state: the invalidation (a ``cierre``), the time (a ``cierre``, in the
  first valid evaluation at or after its limit) and the trailing (an ``acercar_stop``, only
  closer, D13). Each candle is looked at once: the cursors are the set of candles processed.
* **The causes of an evaluation are reduced together:** one ``cierre`` if there is any cause
  of one and none was asked for, with the key of the first in canonical order; else one
  ``acercar_stop`` with the closest level of all its trailing causes. The others are
  recorded with it.
* **Each effect** is the F4 intent with its deterministic key and its canonical request
  (JCS), which a retry resends byte for byte.

Pure, like the signal side."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from fractions import Fraction

from kbot.core.decimal import RoundingEvent, accounting, quantize_to_step
from kbot.core.jcs import canonicalize
from kbot.market.timeutil import MINUTE, floor_to
from kbot.puente.senales import PuenteError, Registro, SenalLeida
from kbot.risk.gate import Intent
from kbot.risk.quantize import exact_text, to_record
from kbot.strategies.ficha import Ficha
from kbot.strategies.frames import step_of
from kbot.strategies.recorded import CandleRow, Observation
from kbot.strategies.rules import Check, Interval, Trail
from tests.unit.puente.aprobada.recorrido import EstadoMinuto, Manifiesto, minutos_resueltos

# The canonical order of the causes of a cierre (§7.4.7).
CANONICO = ("objetivo_pasado", "objetivo_no_representable", "tiempo", "invalidacion")


@dataclass(frozen=True, slots=True)
class Causa:
    tipo: str  # one of CANONICO, or arrastre
    conocida: datetime  # t_con at the entry, rho_n in an evaluation
    vela: datetime | None = None  # the candle of an invalidation or a trailing
    nivel: Decimal | None = None  # the exact level of a trailing
    procedencia: tuple[Interval, ...] = ()


@dataclass(frozen=True, slots=True)
class Efecto:
    clave: str
    intent: Intent
    canonica: str  # the request in its canonical form (JCS), resent byte for byte
    causas: tuple[Causa, ...]


@dataclass(frozen=True, slots=True)
class Inicio:
    """What the bridge decides when the entry is known: the target, or a cierre."""

    objetivo: Decimal | None
    redondeo: RoundingEvent | None
    efecto: Efecto | None


@dataclass(frozen=True, slots=True)
class Vida:
    """A position of the bridge: tied to the version it entered with until it closes."""

    posicion: str
    leida: SenalLeida
    minuto_entrada: datetime  # the minute of the first execution of the entry
    procesadas: frozenset[tuple[str, datetime]] = frozenset()
    cierre: str | None = None  # the key of the cierre already asked for
    efectos: tuple[Efecto, ...] = ()  # in the order they were emitted, the order of consumption


@dataclass(frozen=True, slots=True)
class Gestion:
    vida: Vida
    efectos: tuple[Efecto, ...]  # the new ones
    causas: tuple[Causa, ...]  # every cause found, with or without an effect
    lectura: Manifiesto = field(
        default_factory=Manifiesto
    )  # what it read, for the record and a replay (F5E4B-04)


def _key_part(text: str) -> str:
    if not text or ":" in text:
        raise PuenteError(f"{text!r}: a part of a key without ':'")
    return text


def _stamp(t: datetime) -> str:
    return t.strftime("%Y%m%dT%H%M%SZ")


def clave_cierre(posicion: str, causa: Causa) -> str:
    base = f"cierre:{_key_part(posicion)}:{causa.tipo}"
    if causa.tipo == "invalidacion":
        if causa.vela is None:
            raise PuenteError("an invalidation names its candle")
        return f"{base}:{_stamp(causa.vela)}"
    return base


def clave_acercar(posicion: str, velas: Sequence[datetime], nivel: Decimal) -> str:
    opens = ",".join(_stamp(v) for v in velas)
    # The exact level, of any scale, as the request carries it (F5E4B-01): never quantized here.
    return f"acercar_stop:{_key_part(posicion)}:{opens}:{exact_text(nivel)}"


def canonica(intent: Intent) -> str:
    return canonicalize(to_record(intent)).decode("utf-8")


def _efecto(clave: str, intent: Intent, causas: Sequence[Causa]) -> Efecto:
    return Efecto(clave, intent, canonica(intent), tuple(causas))


def _cierre(vida_or: tuple[str, SenalLeida], cantidad: Decimal, causas, at: datetime) -> Efecto:
    posicion, leida = vida_or
    first = min(causas, key=_canonical_rank)
    clave = clave_cierre(posicion, first)
    intent = Intent(
        intent_id=clave,
        kind="cierre",
        origin="estrategia",
        created_at=at,
        family=leida.version.family,
        strategy_version=leida.version.riesgo,
        signal_id=leida.signal_id,
        symbol=leida.senal.symbol,
        position_id=posicion,
        quantity=cantidad,
    )
    return _efecto(clave, intent, sorted(causas, key=_canonical_rank))


def _canonical_rank(causa: Causa) -> tuple[int, datetime]:
    return (CANONICO.index(causa.tipo), causa.vela or causa.conocida)


def _beyond(d: int, a: Decimal, b: Decimal) -> bool:
    """d (a - b) > 0, exactly."""
    return a > b if d == 1 else a < b


def inicio(
    ficha: Ficha,
    leida: SenalLeida,
    posicion: str,
    media: tuple[Decimal, Decimal],
    stop: Decimal,
    tick: Decimal,
    t_con: datetime,
) -> Inicio:
    """The target of a position when its entry is known (§7.4.6): ``media`` is the exact
    notional and quantity of the whole entry lot (``Simulacion.entrada_media``)."""
    nocional, cantidad = media
    if cantidad <= 0 or tick <= 0:
        raise PuenteError("an entry with a quantity and a tick")
    d = leida.senal.direction
    # The card takes P_e as a float: the nearest one to the exact quotient, with no decimal
    # context of the caller (F5E4B-02). The check against P_e below does not divide.
    p_e = float(Fraction(nocional) / Fraction(cantidad))
    source = ficha.entry_target(leida.senal, p_e, float(stop))
    if source is None:
        return Inicio(None, None, None)
    t = Decimal.from_float(source)
    with accounting():
        past = not _beyond(d, t * cantidad, nocional)  # d (T - P_e) <= 0, without dividing
    if t <= 0 or past:
        return Inicio(
            None,
            None,
            _cierre((posicion, leida), cantidad, [Causa("objetivo_pasado", t_con)], t_con),
        )
    events: list[RoundingEvent] = []
    quantized = quantize_to_step(
        t,
        tick,
        ROUND_CEILING if d == 1 else ROUND_FLOOR,
        reason="objetivo",
        recorder=events.append,
        publish=False,
    )
    trace = events[0] if events else None
    if quantized <= 0:
        cause = Causa("objetivo_no_representable", t_con)
        return Inicio(None, trace, _cierre((posicion, leida), cantidad, [cause], t_con))
    return Inicio(quantized, trace, None)


def gestionar(
    vida: Vida,
    ficha: Ficha,
    abierta: Decimal,
    stop: Decimal,
    filas: Sequence[CandleRow],
    estados: Sequence[EstadoMinuto],
    observaciones: Sequence[Observation],
    e: datetime,
    rho: datetime,
    corte: datetime,
) -> Gestion:
    """One evaluation of a position open with ``abierta`` and the stop in force ``stop``."""
    if any(f.recorded_at > corte for f in filas) or any(s.recorded_at > corte for s in estados):
        raise PuenteError("a row or a state beyond the cut is not visible in it")
    if abierta <= 0:
        return Gestion(vida, (), ())
    senal = vida.leida.senal
    d = senal.direction
    minutes, terminal_at, rows = minutos_resueltos(
        senal.market, senal.symbol, filas, estados, observaciones
    )
    # Without any row the frames cannot be built (F5E4B-03): the candles that need prices wait,
    # recorded as such, and the time still gives its cierre.
    frames = ficha.frames(minutes, downloaded_until=corte) if minutes else None
    causas: list[Causa] = []
    procesadas = set(vida.procesadas)
    comprobadas: list[tuple[str, datetime]] = []
    sin_precio: list[tuple[str, datetime]] = []
    faltan: set[datetime] = set()
    for timeframe, tipo in (
        (ficha.invalidation_timeframe, "invalidacion"),
        (senal.timeframe, "arrastre"),
    ):
        step = step_of(timeframe)
        # The candles that end after the entry minute, as the F3 (§12.3.1): from the first
        # whose opening is after the entry minute minus its step.
        first = vida.minuto_entrada - step + MINUTE
        opened = floor_to(first, step)
        if opened < first:
            opened += step
        while opened + step <= corte:
            minutes_of = [opened + i * MINUTE for i in range(step // MINUTE)]
            missing = [m for m in minutes_of if m not in terminal_at]
            if (tipo, opened) in procesadas:
                pass
            elif missing:
                faltan.update(missing)  # pending: looked at again in a later evaluation
            elif frames is None:
                sin_precio.append((tipo, opened))
            else:
                procesadas.add((tipo, opened))
                comprobadas.append((tipo, opened))
                if tipo == "invalidacion":
                    check = ficha.invalidation(frames, senal, opened)
                    if isinstance(check, Check) and check.exit:
                        causas.append(Causa(tipo, rho, opened, None, check.provenance))
                else:
                    trail = ficha.trailing(frames, senal, opened)
                    if isinstance(trail, Trail):
                        level = Decimal.from_float(trail.level)
                        if level > 0 and _beyond(d, level, stop):
                            causas.append(Causa(tipo, rho, opened, level, trail.provenance))
            opened += step
    limit = ficha.time_limit(vida.minuto_entrada)
    if limit is not None and e >= limit:
        causas.append(Causa("tiempo", rho))
    nuevos: list[Efecto] = []
    cierre = vida.cierre
    exits = [c for c in causas if c.tipo in CANONICO]
    trails = sorted((c for c in causas if c.tipo == "arrastre"), key=lambda c: c.vela or rho)
    if exits and cierre is None:
        efecto = _cierre((vida.posicion, vida.leida), abierta, exits, rho)
        nuevos.append(efecto)
        cierre = efecto.clave
    elif trails and cierre is None and not exits:
        level = stop
        for c in trails:
            if c.nivel is not None and _beyond(d, c.nivel, level):
                level = c.nivel
        clave = clave_acercar(vida.posicion, [c.vela for c in trails if c.vela], level)
        intent = Intent(
            intent_id=clave,
            kind="acercar_stop",
            origin="estrategia",
            created_at=rho,
            family=vida.leida.version.family,
            strategy_version=vida.leida.version.riesgo,
            signal_id=vida.leida.signal_id,
            symbol=senal.symbol,
            position_id=vida.posicion,
            new_stop=level,
        )
        nuevos.append(_efecto(clave, intent, trails))
    nueva = replace(
        vida,
        procesadas=frozenset(procesadas),
        cierre=cierre,
        efectos=(*vida.efectos, *nuevos),
    )
    lectura = Manifiesto(
        tuple(sorted((r.open_time, r.recorded_at) for r in rows)),
        tuple(sorted(terminal_at.items())),
        tuple(sorted(faltan)),
        tuple(comprobadas),
        tuple(sin_precio),
    )
    return Gestion(nueva, tuple(nuevos), tuple(causas), lectura)


def registrar(registro: Registro, gestiones: Mapping[str, Gestion]) -> Registro:
    """The record of an evaluation with the reading of each position managed in it (F5E4B-04):
    a replay of a position takes its rows and states with ``recorrido.segun``."""
    return replace(registro, posiciones=tuple(sorted((p, g.lectura) for p, g in gestiones.items())))


__all__ = [
    "CANONICO",
    "Causa",
    "Efecto",
    "Gestion",
    "Inicio",
    "Vida",
    "canonica",
    "clave_acercar",
    "clave_cierre",
    "gestionar",
    "inicio",
    "registrar",
]
