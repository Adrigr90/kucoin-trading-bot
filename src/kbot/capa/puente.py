"""The bridge over the base (``02`` §7.5.8 and §7.5.17): each evaluation of ``kbot.puente`` with
what the base has, and its record, in one transaction of class ``riesgo``.

* **``preparar``**, before an evaluation and without the account: the state of the bridge, taken
  from the base when it is not the one the process keeps; the candles of each instrument with
  something to look at, up to the cut; and the same decisions in a rehearsal, so that the
  evaluation finds its frames made. It loads one instrument each time, the lives first.
* **``evaluar_puente``** takes the account: that instant is ``rho_n``. It reads what is visible in
  the cut and, of the gate and the simulator, what is known at ``rho_n``; decides with ``resolver``,
  and leaves the evaluation, the steps of the signals, the cursors, the manifests and the effects
  with ``trading.record_bridge``.
* **A lost evaluation writes nothing** (``Perdida``): out of its tolerance, or without the candles
  of a life or of a signal that waits. Which ones counted is what the base has.
* **A new signal waits for its candles.** Until they are loaded it is as one not visible yet
  (§7.4.2): it is not read, the record says so, and its decision may end as ``tarde``.
* **The state is the one of the base,** or nothing is decided. What the process keeps, the candles
  included, comes from rows that never change: a transaction that fails leaves nothing wrong.

``resolver`` is pure: with the state before, the candles and what the record says, it gives the
same request byte for byte (§7.4.8)."""

from __future__ import annotations

import functools
import json
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import (
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from types import MappingProxyType
from typing import Any, Final, Literal

import psycopg
from psycopg.types.json import Jsonb

from kbot.capa import alimento, velas
from kbot.capa.captura import Par
from kbot.capa.cuenta import en_cuenta
from kbot.capa.riesgo import huella
from kbot.capa.vidas import VidaRota
from kbot.core.jcs import canonicalize
from kbot.market.timeutil import MINUTE, floor_to
from kbot.puente.calendario import Calendario
from kbot.puente.gestion import Causa, Gestion, Vida, canonica, gestionar, registrar
from kbot.puente.recorrido import Manifiesto, recorrer
from kbot.puente.senales import (
    VIGENCIA,
    EstadoPuente,
    Evaluado,
    Lado,
    Lectura,
    Ocupacion,
    PuenteError,
    Referencia,
    Resultado,
    SenalLeida,
    Terminal,
    Version,
    clave_entrada,
    evaluar,
)
from kbot.puente.velas import DIA, HISTORIA, Velas, Vistas, ventana
from kbot.risk.quantize import exact_text
from kbot.strategies.ficha import Ficha
from kbot.strategies.frames import ONE_MINUTE
from kbot.strategies.regime import Direction, Volatility
from kbot.strategies.rules import Interval, Signal

FORMATO: Final = 1
# An evaluation brings only what is missing since the last reading: with one older than this, the
# candles are read before it, without the account.
ATRASO: Final = timedelta(hours=1)
VACIO: Final[Mapping[Any, Any]] = MappingProxyType({})
# The cards compare their floats with the decimals of their parameters. The context of the ledger
# refuses that, and the one of the caller could round: they run in the one svc-strategy has.
CONTEXTO: Final = Context(
    prec=28, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow]
)

ULTIMA: Final = """
SELECT max(b.evaluated_at) FROM trading.bridge_evaluations b WHERE b.paper_account_id = %s
"""

# The visible signals of the installed cards that no evaluation of the account has read.
NUEVAS: Final = """
SELECT s.signal_id::text
FROM trading.signals s
JOIN unnest(%(familias)s::text[], %(huellas)s::text[]) AS f(family, params_hash)
    USING (family, params_hash)
WHERE s.recorded_at <= %(corte)s AND s.signal_at >= %(desde)s AND NOT EXISTS (
    SELECT 1 FROM trading.bridge_signal_states b
    WHERE b.paper_account_id = %(cuenta)s AND b.signal_id = s.signal_id
)
"""

SENALES: Final = """
SELECT s.signal_id::text, s.family, s.code_commit, s.params_hash, s.market, s.symbol, s.timeframe,
       s.open_time, s.direction, s.signal_at, s.context_open, s.context_direction,
       s.context_volatility, s.signal_direction, s.signal_volatility, s.levels, s.provenance,
       s.recorded_at
FROM trading.signals s
WHERE s.signal_id = ANY(%s::uuid[])
"""

PENDIENTES: Final = """
SELECT b.signal_id::text
FROM trading.bridge_signal_states b
WHERE b.paper_account_id = %s AND NOT b.terminal AND NOT EXISTS (
    SELECT 1 FROM trading.bridge_signal_states t
    WHERE t.paper_account_id = b.paper_account_id AND t.signal_id = b.signal_id AND t.terminal
)
"""

TERMINALES: Final = """
SELECT b.signal_id::text, b.state, s.signal_at
FROM trading.bridge_signal_states b
JOIN trading.signals s USING (signal_id)
WHERE b.paper_account_id = %s AND b.terminal AND s.signal_at >= %s
"""

VALIDAS: Final = """
SELECT b.evaluated_at FROM trading.bridge_evaluations b
WHERE b.paper_account_id = %s AND b.evaluated_at >= %s
"""

ENTRADAS: Final = """
SELECT e.key FROM trading.bridge_effects e
WHERE e.paper_account_id = %s AND e.kind = 'entrada'
"""

# X of an entry is in the record of its evaluation.
CUERPOS: Final = """
SELECT e.key, i.market, i.symbol, b.body
FROM trading.bridge_effects e
JOIN trading.intents i ON i.intent_id = e.key
JOIN trading.bridge_evaluations b
    ON b.paper_account_id = e.paper_account_id AND b.evaluated_at = e.evaluated_at
WHERE e.paper_account_id = %s AND e.kind = 'entrada' AND e.key = ANY(%s::text[])
"""

# When an entry gave back its instrument (§7.4.5): refused by the layer or by the gate, not
# admitted, ended without an execution, or its position closed, by the lot that closed it.
LIBERACIONES: Final = """
SELECT k.clave, least(f.refused_at, d.evaluated_at, c.consumed_at, r.ended_at, l.known_at)
FROM unnest(%s::text[]) AS k(clave)
LEFT JOIN trading.intent_refusals f ON f.intent_id = k.clave
LEFT JOIN LATERAL (
    SELECT v.evaluated_at
    FROM trading.risk_decisions d
    JOIN trading.risk_evaluations v USING (evaluation_id)
    WHERE d.intent_id = k.clave AND NOT d.consumable
) d ON true
LEFT JOIN trading.consumptions c ON c.intent_id = k.clave AND c.outcome = 'vencida'
LEFT JOIN trading.risk_reservations o ON o.intent_id = k.clave
LEFT JOIN trading.reservation_ends r
    ON r.reservation_id = o.reservation_id AND r.outcome <> 'ejecutada'
LEFT JOIN LATERAL (
    SELECT s.status FROM trading.position_states s
    WHERE s.paper_account_id = o.paper_account_id AND s.position_id = o.position_id
    ORDER BY s.seq DESC LIMIT 1
) s ON true
LEFT JOIN LATERAL (
    SELECT t.known_at
    FROM trading.sim_orders m
    JOIN trading.lots t USING (paper_account_id, order_id)
    WHERE m.paper_account_id = o.paper_account_id AND m.position_id = o.position_id
      AND s.status = 'cerrada'
    ORDER BY t.seq DESC LIMIT 1
) l ON true
"""

ABIERTAS: Final = """
SELECT p.position_id, p.market, p.symbol,
       CASE p.market WHEN 'FUTURES' THEN s.contracts ELSE q.quantity END, t.stop
FROM trading.paper_positions p
LEFT JOIN LATERAL (
    SELECT * FROM trading.position_states s
    WHERE s.paper_account_id = p.paper_account_id AND s.position_id = p.position_id
    ORDER BY s.seq DESC LIMIT 1
) s ON true
LEFT JOIN LATERAL (
    SELECT t.stop FROM trading.position_stops t
    WHERE t.paper_account_id = p.paper_account_id AND t.position_id = p.position_id
    ORDER BY t.seq DESC LIMIT 1
) t ON true
LEFT JOIN LATERAL (
    SELECT sum(m.amount) AS quantity
    FROM ledger.accounts a
    JOIN ledger.postings m USING (ledger_account_id)
    WHERE a.paper_account_id = p.paper_account_id AND a.kind = 'spot_qty'
      AND a.position_id = p.position_id
) q ON p.market = 'SPOT'
WHERE p.paper_account_id = %s AND s.status IS DISTINCT FROM 'cerrada'
ORDER BY p.position_id
"""

VIDAS: Final = """
SELECT p.position_id, p.correlation_id, p.strategy_version, p.opened_at, (
    SELECT e.key FROM trading.bridge_effects e
    WHERE e.paper_account_id = p.paper_account_id AND e.position_id = p.position_id
      AND e.kind = 'cierre'
    ORDER BY e.seq LIMIT 1
)
FROM trading.paper_positions p
WHERE p.paper_account_id = %s AND p.position_id = ANY(%s::text[])
"""

CURSORES: Final = """
SELECT c.position_id, c.kind, c.open_time FROM trading.bridge_cursors c
WHERE c.paper_account_id = %s AND c.position_id = ANY(%s::text[])
"""

# What the bridge asked for and nobody has decided: in the order of the effects.
SIN_DECIDIR: Final = """
SELECT e.kind, e.key, e.request_sha256
FROM trading.bridge_effects e
WHERE e.paper_account_id = %s AND e.kind <> 'objetivo'
  AND NOT EXISTS (SELECT 1 FROM trading.risk_decisions d WHERE d.intent_id = e.key)
  AND NOT EXISTS (SELECT 1 FROM trading.intent_refusals r WHERE r.intent_id = e.key)
ORDER BY e.seq
"""

REGISTRAR: Final = "SELECT trading.record_bridge(%s, %s)"


@dataclass(frozen=True)
class Servicio:
    """What the process brings: the installed cards, by family and hash of their parameters, and
    the versioned conventions of the bridge."""

    cuenta: int
    run_id: str
    fichas: Mapping[tuple[str, str], Ficha]
    # The version for the risk (§6.11.12) of a commit and a hash; None while it is not known.
    version: Callable[[str, str], str | None]
    calendario: Calendario
    L: timedelta
    V: timedelta

    @functools.cached_property
    def temporalidades(self) -> tuple[str, ...]:
        """The timeframes whose bars any of the cards looks at."""
        found: set[str] = set()
        for ficha in self.fichas.values():
            p = ficha.params
            found |= {p.context, p.signal, p.execution, ficha.invalidation_timeframe}
            found |= set(ficha.indicators())
        return tuple(sorted(found - {ONE_MINUTE}))

    def ficha(self, version: Version) -> Ficha:
        try:
            return self.fichas[version.family, version.params_hash]
        except KeyError:
            raise PuenteError(f"{version}: its card is not installed") from None


@dataclass(frozen=True)
class Memoria:
    """What the process keeps between evaluations. A process starts with nothing."""

    velas: Mapping[Par, Velas] = VACIO
    estado: EstadoPuente | None = None  # None: to be taken from the base
    vidas: Mapping[str, Vida] = VACIO  # the open ones, by position


@dataclass(frozen=True)
class Abierta:
    position_id: str
    par: Par
    cantidad: Decimal
    stop: Decimal


@dataclass(frozen=True)
class Leido:
    """What an evaluation reads besides the candles, which goes to its record."""

    e: datetime
    rho: datetime
    senales: tuple[SenalLeida, ...]  # the new ones
    sin_cargar: tuple[str, ...]  # visible, and not read yet
    abiertas: tuple[Abierta, ...]
    liberaciones: Mapping[str, datetime]
    lote: alimento.Corte | None = None
    # P_ref of the instruments with a decision to judge, or why there is none
    referencias: Mapping[Par, tuple[Referencia | None, str | None]] = VACIO


@dataclass(frozen=True)
class Pedido:
    """An intent registered by the bridge, for the gate."""

    clase: str
    clave: str
    sha256: str


@dataclass(frozen=True)
class Perdida:
    """The evaluation is not made, and why. With ``pronto`` it can still be."""

    e: datetime
    rho: datetime
    motivo: Literal["pronto", "fuera_de_plazo", "ya_evaluada", "sin_estado", "sin_cargar"]


@dataclass(frozen=True)
class Evaluacion:
    e: datetime
    rho: datetime
    resultados: tuple[Resultado, ...]
    pedidos: tuple[Pedido, ...]
    sin_cargar: tuple[str, ...]


@dataclass(frozen=True)
class Resuelto:
    evaluado: Evaluado
    gestiones: Mapping[str, Gestion]
    solicitud: Mapping[str, Any]
    pedidos: tuple[Pedido, ...]


# --- from here, what is decided without the base ------------------------------------------


def _par(senal: Signal) -> Par:
    return senal.market, senal.symbol


def _fijo[**P, T](fn: Callable[P, T]) -> Callable[P, T]:
    """``fn`` in ``CONTEXTO``, whatever the decimal context of the caller."""

    @functools.wraps(fn)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> T:
        with localcontext(CONTEXTO):
            return fn(*args, **kwargs)

    return wrapped


@_fijo
def resolver(servicio: Servicio, memoria: Memoria, leido: Leido) -> Resuelto:
    """An evaluation with what it read, and the request that records it."""
    if memoria.estado is None:
        raise PuenteError("the bridge has no state")
    estado, corte = memoria.estado, servicio.calendario.corte(leido.e)
    versiones = {s.version for s in (*estado.pendientes.values(), *leido.senales)}
    fichas = {(v.family, v.params_hash, v.code_commit): servicio.ficha(v) for v in versiones}
    pares = {_par(s.senal) for s in (*estado.pendientes.values(), *leido.senales)}
    lados = {
        par: Lado(
            # an occupied instrument without signals says only when it was given back
            memoria.velas[par] if par in pares else Velas(*par, floor_to(corte, DIA), ()),
            leido.referencias.get(par, (None, None))[0],
            leido.liberaciones,
        )
        for par in pares | set(estado.ocupaciones)
    }
    evaluado = evaluar(
        estado, Lectura(leido.e, leido.rho, leido.senales, lados), fichas, servicio.calendario
    )
    gestiones = {
        a.position_id: gestionar(
            vida := memoria.vidas[a.position_id],
            servicio.ficha(vida.leida.version),
            a.cantidad,
            a.stop,
            memoria.velas[a.par],
            leido.e,
            leido.rho,
            corte,
        )
        for a in leido.abiertas
    }
    evaluado = replace(evaluado, registro=registrar(evaluado.registro, gestiones))
    solicitud, pedidos = _solicitud(servicio, leido, evaluado, gestiones)
    return Resuelto(evaluado, gestiones, solicitud, pedidos)


@_fijo
def a_juzgar(servicio: Servicio, memoria: Memoria, leido: Leido) -> tuple[Par, ...]:
    """The instruments with a decision whose evaluation is this one: those that need P_ref."""
    if memoria.estado is None:
        raise PuenteError("the bridge has no state")
    found = set()
    for leida in (*memoria.estado.pendientes.values(), *leido.senales):
        par = _par(leida.senal)
        walk = recorrer(servicio.ficha(leida.version), leida.senal, memoria.velas[par])
        decision = walk.decision
        if decision is None or not decision.decided:
            continue
        if servicio.calendario.juicio(decision.at) == leido.e:
            found.add(par)
    return tuple(sorted(found))


def _texto(value: object) -> str:
    return canonicalize(value).decode("utf-8")


def _solicitud(
    servicio: Servicio, leido: Leido, evaluado: Evaluado, gestiones: Mapping[str, Gestion]
) -> tuple[dict[str, Any], tuple[Pedido, ...]]:
    """The request of ``trading.record_bridge``: the effects of the lives first, by position."""
    cuerpo = _texto(_cuerpo(servicio, leido, evaluado, gestiones))
    fin = {r.signal_id: r.estado for r in evaluado.resultados}
    leidas = {s.signal_id: "pendiente" for s in leido.senales}
    readings = [
        {"position_id": position, "manifest": text, "manifest_sha256": huella(text)}
        for position, lectura in evaluado.registro.posiciones
        if (text := _manifiesto(lectura)) is not None
    ]
    efectos = [
        {
            "kind": efecto.intent.kind,
            "key": efecto.clave,
            "request": efecto.canonica,
            "request_sha256": huella(efecto.canonica),
        }
        for _, gestion in sorted(gestiones.items())
        for efecto in gestion.efectos
    ]
    for entrada in evaluado.entradas:
        text = canonica(entrada.intent)
        efectos.append(
            {
                "kind": entrada.intent.kind,
                "key": entrada.clave,
                "request": text,
                "request_sha256": huella(text),
                "deadline": entrada.plazo.isoformat(),
            }
        )
    solicitud = {
        "evaluated_at": leido.e.isoformat(),
        "body": cuerpo,
        "body_sha256": huella(cuerpo),
        "signals": [
            {"signal_id": signal_id, "state": state}
            for signal_id, state in sorted((leidas | fin).items())
        ],
        "cursors": [
            {"position_id": position, "kind": kind, "open_time": opened.isoformat()}
            for position, lectura in evaluado.registro.posiciones
            for kind, opened in lectura.comprobadas
        ],
        "readings": readings,
        "effects": efectos,
    }
    pedidos = tuple(Pedido(e["kind"], e["key"], e["request_sha256"]) for e in efectos)
    return solicitud, pedidos


def _cuerpo(
    servicio: Servicio, leido: Leido, evaluado: Evaluado, gestiones: Mapping[str, Gestion]
) -> dict[str, Any]:
    """The record of an evaluation (§7.4.2): with it and the rows it names, the same comes out."""
    registro, calendario = evaluado.registro, servicio.calendario
    decided = {clave_entrada(r.signal_id): r.d for r in evaluado.resultados}
    return {
        "formato": FORMATO,
        "run_id": servicio.run_id,
        "convenciones_us": {
            name: value // timedelta(microseconds=1)
            for name, value in (
                ("cadencia", calendario.cadencia),
                ("margen", calendario.margen),
                ("tolerancia", calendario.tolerancia),
                ("admision", calendario.admision),
                ("L", servicio.L),
                ("V", servicio.V),
            )
        },
        "e": registro.e,
        "rho": registro.rho,
        "corte": registro.corte,
        "senales": registro.senales,
        "sin_cargar": leido.sin_cargar,
        "velas": [
            {
                "market": par[0],
                "symbol": par[1],
                "vistas": [_vistas(v) for v in registro.vistas.get(par, ())],
                "faltan": registro.faltan.get(par, ()),
            }
            for par in sorted({*registro.vistas, *registro.faltan})
        ],
        "liberaciones": [
            {"clave": clave, "hasta": hasta} for clave, hasta in sorted(leido.liberaciones.items())
        ],
        "lote": None
        if leido.lote is None
        else {"batch_id": leido.lote.lote, "hasta": leido.lote.hasta},
        "referencias": [
            {"market": par[0], "symbol": par[1], "motivo": why, **_referencia(found)}
            for par, (found, why) in sorted(leido.referencias.items())
        ],
        "elegibles": [
            {"market": par[0], "symbol": par[1], "x": x, "senales": eligible}
            for par, x, eligible in registro.elegibles
        ],
        "resultados": [_resultado(r) for r in evaluado.resultados],
        "entradas": [
            {"clave": o.clave, "x": decided[o.clave], "plazo": o.plazo} for o in evaluado.entradas
        ],
        "posiciones": [
            {
                "position_id": a.position_id,
                "cantidad": exact_text(a.cantidad),
                "stop": exact_text(a.stop),
                "causas": [_causa(c) for c in gestiones[a.position_id].causas],
            }
            for a in leido.abiertas
        ],
    }


def _tramos(intervals: Iterable[Interval]) -> list[list[datetime]]:
    return [[a, b] for a, b in intervals]


def _vistas(vistas: Vistas) -> dict[str, Any]:
    return {
        "desde": vistas.desde,
        "hasta": vistas.hasta,
        "huecos": _tramos(vistas.huecos),
        "multiplicadores": [
            [o.observed_at, None if o.multiplier is None else exact_text(o.multiplier)]
            for o in vistas.multiplicadores
        ],
        "sha256": vistas.sha256,
    }


def _referencia(referencia: Referencia | None) -> dict[str, Any]:
    if referencia is None:
        return {}
    precio = exact_text(referencia.precio)
    return {"precio": precio, "tau": referencia.tau, "t_lib": referencia.t_lib}


def _resultado(r: Resultado) -> dict[str, Any]:
    out = {"signal_id": r.signal_id, "estado": r.estado, "d": r.d, "juicio": r.juicio}
    if r.decision is not None:
        out |= {
            "disparo": r.decision.trigger_open,
            "cierre": None if r.decision.trigger_close is None else repr(r.decision.trigger_close),
            "stop": None if r.decision.stop is None else repr(r.decision.stop),
            "procedencia": _tramos(r.decision.provenance),
        }
    if r.r_est is not None:
        out["r_est"] = exact_text(r.r_est)
    return out


def _causa(causa: Causa) -> dict[str, Any]:
    return {
        "tipo": causa.tipo,
        "vela": causa.vela,
        "nivel": None if causa.nivel is None else exact_text(causa.nivel),
        "procedencia": _tramos(causa.procedencia),
    }


def _manifiesto(lectura: Manifiesto) -> str | None:
    """The manifest of a life; None if it looked at no candle and none was missing."""
    if not (lectura.faltan or lectura.comprobadas or lectura.sin_precio):
        return None
    return _texto(
        {
            "formato": FORMATO,
            "faltan": lectura.faltan,
            "comprobadas": [[kind, opened] for kind, opened in lectura.comprobadas],
            "sin_precio": [[kind, opened] for kind, opened in lectura.sin_precio],
            "vistas": None if lectura.vistas is None else _vistas(lectura.vistas),
        }
    )


# --- what it reads ------------------------------------------------------------------------


def _ultima(conn: psycopg.Connection, cuenta: int) -> datetime | None:
    row = conn.execute(ULTIMA, (cuenta,)).fetchone()
    return None if row is None else row[0]


def _leidas(
    conn: psycopg.Connection, servicio: Servicio, ids: Iterable[str]
) -> tuple[dict[str, SenalLeida], list[str]]:
    """The signals of ``ids``, and those whose version for the risk is not known."""
    wanted = sorted(ids)
    found: dict[str, SenalLeida] = {}
    sin_version: list[str] = []
    for signal_id, *row in conn.execute(SENALES, (wanted,)) if wanted else ():
        family, commit, digest, market, symbol, timeframe, opened, direction, at = row[:9]
        context_open, *labels, levels, provenance, recorded_at = row[9:]
        riesgo = servicio.version(commit, digest)
        if riesgo is None:
            sin_version.append(signal_id)
            continue
        directions = [None if label is None else Direction(label) for label in labels[::2]]
        volatilities = [None if label is None else Volatility(label) for label in labels[1::2]]
        senal = Signal(
            family=family,
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            open_time=opened,
            direction=direction,
            at=at,
            context_open=context_open,
            levels=tuple(sorted((name, float(value)) for name, value in levels.items())),
            context_regime=(directions[0], volatilities[0]),
            signal_regime=(directions[1], volatilities[1]),
            provenance=tuple(
                (datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in provenance
            ),
        )
        version = Version(family, digest, commit, riesgo)
        found[signal_id] = SenalLeida(signal_id, senal, version, recorded_at)
    if len(found) + len(sin_version) != len(wanted):
        raise PuenteError(f"signals that the base does not have: {set(wanted) - set(found)}")
    return found, sin_version


def leida_de(
    conn: psycopg.Connection, servicio: Servicio, signal_id: str, riesgo: str
) -> SenalLeida:
    """The signal of an entry, with the version for the risk ``riesgo`` that it entered with,
    whatever the code says now."""
    entered = replace(servicio, version=lambda _, digest: digest)
    leida = _leidas(conn, entered, [signal_id])[0][signal_id]
    return replace(leida, version=replace(leida.version, riesgo=riesgo))


def _nuevas(
    conn: psycopg.Connection, servicio: Servicio, corte: datetime
) -> tuple[dict[str, SenalLeida], list[str]]:
    given = {
        "familias": [family for family, _ in servicio.fichas],
        "huellas": [digest for _, digest in servicio.fichas],
        "corte": corte,
        "desde": corte - VIGENCIA,
        "cuenta": servicio.cuenta,
    }
    return _leidas(conn, servicio, [signal_id for (signal_id,) in conn.execute(NUEVAS, given)])


def _abiertas(conn: psycopg.Connection, cuenta: int) -> tuple[Abierta, ...]:
    found = []
    for position_id, market, symbol, quantity, stop in conn.execute(ABIERTAS, (cuenta,)):
        if quantity is None or quantity <= 0 or stop is None:
            raise VidaRota(f"{position_id}: open with {quantity} and the stop {stop}")
        found.append(Abierta(position_id, (market, symbol), Decimal(quantity), stop))
    return tuple(found)


def _vidas(
    conn: psycopg.Connection,
    servicio: Servicio,
    conocidas: Mapping[str, Vida],
    abiertas: Sequence[Abierta],
) -> dict[str, Vida]:
    """The lives of ``abiertas``: those the process keeps, and the others from the base."""
    cuenta, faltan = servicio.cuenta, [
        a.position_id for a in abiertas if a.position_id not in conocidas
    ]  # fmt: skip
    nuevas: dict[str, Vida] = {}
    if faltan:
        rows = conn.execute(VIDAS, (cuenta, faltan)).fetchall()
        procesadas: defaultdict[str, set[tuple[str, datetime]]] = defaultdict(set)
        for position_id, kind, opened in conn.execute(CURSORES, (cuenta, faltan)):
            procesadas[position_id].add((kind, opened))
        # its version for the risk is the one it entered with, whatever the code says now
        entered = replace(servicio, version=lambda _, digest: digest)
        leidas, _ = _leidas(conn, entered, {signal_id for _, signal_id, *_ in rows})
        for position_id, signal_id, riesgo, opened_at, cierre in rows:
            leida = leidas[signal_id]
            nuevas[position_id] = Vida(
                position_id,
                replace(leida, version=replace(leida.version, riesgo=riesgo)),
                floor_to(opened_at, MINUTE),
                frozenset(procesadas[position_id]),
                cierre,
            )
    return {a.position_id: (conocidas | nuevas)[a.position_id] for a in abiertas}


def _liberaciones(conn: psycopg.Connection, claves: Sequence[str]) -> dict[str, datetime]:
    if not claves:
        return {}
    rows = conn.execute(LIBERACIONES, (list(claves),))
    return {clave: hasta for clave, hasta in rows if hasta is not None}


def _ocupadas(estado: EstadoPuente) -> list[str]:
    """The entries that the state remembers. Those already given back too: the record of each
    evaluation says when, and a replay needs no other one."""
    return sorted(o.clave for found in estado.ocupaciones.values() for o in found)


def recuperar(conn: psycopg.Connection, servicio: Servicio, memoria: Memoria) -> Memoria:
    """The state that the last evaluation of the base left (§7.4.8). An occupation comes without
    its end, which the next evaluation reads as any other."""
    cuenta, ultima = servicio.cuenta, _ultima(conn, servicio.cuenta)
    abiertas = _abiertas(conn, cuenta)
    vidas = MappingProxyType(_vidas(conn, servicio, VACIO, abiertas))
    if ultima is None:
        return Memoria(memoria.velas, EstadoPuente(), vidas)
    corte = servicio.calendario.corte(ultima)
    ids = [signal_id for (signal_id,) in conn.execute(PENDIENTES, (cuenta,))]
    pendientes, sin_version = _leidas(conn, servicio, ids)
    if sin_version:
        raise PuenteError(f"signals that wait, without a version for the risk: {sin_version}")
    entradas = [clave for (clave,) in conn.execute(ENTRADAS, (cuenta,))]
    libres = _liberaciones(conn, entradas)
    ocupan = [c for c in entradas if c not in libres or libres[c] > corte]
    ocupaciones: defaultdict[Par, list[Ocupacion]] = defaultdict(list)
    for clave, market, symbol, body in conn.execute(CUERPOS, (cuenta, ocupan)) if ocupan else ():
        (x,) = [e["x"] for e in json.loads(body)["entradas"] if e["clave"] == clave]
        ocupaciones[market, symbol].append(Ocupacion(clave, datetime.fromisoformat(x)))
    desde = corte - VIGENCIA
    estado = EstadoPuente(
        MappingProxyType(pendientes),
        MappingProxyType(
            {s: Terminal(state, d_s) for s, state, d_s in conn.execute(TERMINALES, (cuenta, desde))}
        ),
        frozenset(e for (e,) in conn.execute(VALIDAS, (cuenta, desde))),
        MappingProxyType(
            {
                par: tuple(sorted(found, key=lambda o: (o.desde, o.clave)))
                for par, found in sorted(ocupaciones.items())
            }
        ),
        ultima,
    )
    return Memoria(memoria.velas, estado, vidas)


def sin_decidir(conn: psycopg.Connection, cuenta: int) -> tuple[Pedido, ...]:
    """What the bridge asked for and the gate has not answered yet, in its order."""
    return tuple(Pedido(*row) for row in conn.execute(SIN_DECIDIR, (cuenta,)))


# --- the candles, before the evaluation ----------------------------------------------------


@dataclass
class _Necesidad:
    """From when an instrument is looked at, and from when minute by minute."""

    desde: datetime
    minutos: datetime
    orden: int  # the lives, the signals that wait, the entries, the new signals and the others


def _necesidades(
    memoria: Memoria, nuevas: Iterable[SenalLeida], corte: datetime, pares: Iterable[Par]
) -> dict[Par, _Necesidad]:
    estado = memoria.estado or EstadoPuente()
    # any signal that may still be read fits, and the last candles are kept by minutes
    desde = floor_to(corte - VIGENCIA, DIA) - HISTORIA
    minutos = floor_to(corte, DIA) - DIA
    found: dict[Par, _Necesidad] = {}

    def pide(par: Par, orden: int) -> _Necesidad:
        return found.setdefault(par, _Necesidad(desde, minutos, orden))

    def senal(leida: SenalLeida, orden: int) -> None:
        need = pide(_par(leida.senal), orden)
        need.desde = min(need.desde, ventana(leida.senal))
        need.minutos = min(need.minutos, floor_to(leida.senal.open_time, DIA))

    for vida in memoria.vidas.values():
        need = pide(_par(vida.leida.senal), 0)
        need.desde = min(need.desde, ventana(vida.leida.senal))
    for leida in estado.pendientes.values():
        senal(leida, 1)
    for par in estado.ocupaciones:
        pide(par, 2)
    for leida in nuevas:
        senal(leida, 3)
    for par in pares:
        pide(par, 4)
    return found


def _cubre(found: Velas | None, desde: datetime, minutos: datetime | None) -> bool:
    """Whether a memory only lacks what came after its last reading."""
    return (
        found is not None
        and found.leida
        and found.desde <= desde
        and (minutos is None or found.con_minutos(minutos))
    )


@contextmanager
def _lectura(conn: psycopg.Connection) -> Iterator[None]:
    """Statements without the account, each one over what is committed when it begins."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY")
        conn.execute("SET LOCAL TimeZone = 'UTC'")
        yield


def preparar(
    conn: psycopg.Connection,
    servicio: Servicio,
    memoria: Memoria,
    e: datetime,
    pares: Iterable[Par] = (),
) -> tuple[Memoria, int]:
    """What the evaluation ``e`` needs in memory, and how many instruments are still to be
    loaded. ``pares`` are others to have ready, the last ones."""
    corte = servicio.calendario.corte(e)
    with _lectura(conn):
        if memoria.estado is None or memoria.estado.ultima != _ultima(conn, servicio.cuenta):
            memoria = recuperar(conn, servicio, memoria)
        abiertas = _abiertas(conn, servicio.cuenta)
        vidas = MappingProxyType(_vidas(conn, servicio, memoria.vidas, abiertas))
        memoria = replace(memoria, vidas=vidas)
        nuevas, sin_version = _nuevas(conn, servicio, corte)
        necesita = _necesidades(memoria, nuevas.values(), corte, pares)
        held = {
            par: found
            for par, found in memoria.velas.items()
            if par in necesita and _cubre(found, necesita[par].desde, necesita[par].minutos)
        }
        for emptied in velas.observar(conn, held.values(), corte):
            del held[emptied.market, emptied.symbol]
        faltan = sorted((need.orden, par) for par, need in necesita.items() if par not in held)
        if faltan:
            _, par = faltan.pop(0)
            loaded = Velas(*par, necesita[par].desde, servicio.temporalidades)
            velas.observar(conn, [loaded], corte)
            held[par] = loaded
        velas.leer(conn, list(held.values()), corte)
        for par, found in held.items():
            found.soltar(necesita[par].desde, necesita[par].minutos)
        memoria = replace(memoria, velas=MappingProxyType(held))
        ultima = memoria.estado.ultima if memoria.estado is not None else None
        if ultima is None or ultima < e:
            leido = _leido(memoria, e, e, corte, nuevas, sin_version, abiertas)
            if leido is not None:
                resolver(servicio, memoria, leido)  # its frames are made; the rest is thrown away
    return memoria, len(faltan)


# --- the evaluation ------------------------------------------------------------------------


def _leido(
    memoria: Memoria,
    e: datetime,
    rho: datetime,
    corte: datetime,
    nuevas: Mapping[str, SenalLeida],
    sin_version: Sequence[str],
    abiertas: tuple[Abierta, ...],
    esperan: Collection[str] = (),
) -> Leido | None:
    """What an evaluation takes of what it sees; None if a life, or a signal that waits, does not
    have its candles. The new ones of ``esperan`` are left for later, whatever there is of them."""
    if memoria.estado is None:
        return None

    def lista(senal: Signal, minutos: datetime | None) -> bool:
        found = memoria.velas.get(_par(senal))
        return _cubre(found, ventana(senal), minutos) and corte - found.corte <= ATRASO

    vidas, pendientes = memoria.vidas.values(), memoria.estado.pendientes.values()
    if not all(lista(v.leida.senal, None) for v in vidas):
        return None
    if not all(lista(s.senal, s.senal.open_time) for s in pendientes):
        return None
    leidas = [
        i for i, s in sorted(nuevas.items())
        if i not in esperan and lista(s.senal, s.senal.open_time)
    ]  # fmt: skip
    sin_cargar = sorted({*sin_version, *nuevas} - set(leidas))
    return Leido(e, rho, tuple(nuevas[i] for i in leidas), tuple(sin_cargar), abiertas, VACIO)


def evaluar_puente(
    conn: psycopg.Connection,
    servicio: Servicio,
    memoria: Memoria,
    e: datetime,
    esperan: Collection[str] = (),
) -> tuple[Memoria, Evaluacion | Perdida]:
    """The evaluation ``e``, recorded, or why it is lost. The memory that comes back is the one to
    keep, once this returns: with any exception, the one of before.

    ``esperan`` is only for who gives a recorded evaluation again (§7.8.6): the signals that it
    said that it had not loaded, which are left unread although now there is everything."""
    corte = servicio.calendario.corte(e)

    def trabajo(conn: psycopg.Connection, rho: datetime) -> tuple[Memoria, Evaluacion | Perdida]:
        if not servicio.calendario.valida(e, rho):
            return memoria, Perdida(e, rho, "pronto" if rho < e else "fuera_de_plazo")
        ultima = _ultima(conn, servicio.cuenta)
        if ultima is not None and ultima >= e:
            return memoria, Perdida(e, rho, "ya_evaluada")
        if memoria.estado is None or memoria.estado.ultima != ultima:
            return memoria, Perdida(e, rho, "sin_estado")
        abiertas = _abiertas(conn, servicio.cuenta)
        vidas = MappingProxyType(_vidas(conn, servicio, memoria.vidas, abiertas))
        nuevas, sin_version = _nuevas(conn, servicio, corte)
        actual = replace(memoria, vidas=vidas)
        velas.observar(conn, _velas(actual, nuevas.values()), corte)
        leido = _leido(actual, e, rho, corte, nuevas, sin_version, abiertas, esperan)
        if leido is None:
            return memoria, Perdida(e, rho, "sin_cargar")
        velas.leer(conn, _velas(actual, leido.senales), corte)
        leido = replace(leido, liberaciones=_liberaciones(conn, _ocupadas(memoria.estado)))
        if pares := a_juzgar(servicio, actual, leido):
            leido = _con_referencias(conn, servicio, leido, pares)
        resuelto = resolver(servicio, actual, leido)
        conn.execute(REGISTRAR, (servicio.cuenta, Jsonb(resuelto.solicitud)))
        after = Memoria(
            memoria.velas,
            resuelto.evaluado.estado,
            # what was asked for is in the base: a life keeps only what decides the next ones
            MappingProxyType(
                {p: replace(g.vida, efectos=()) for p, g in resuelto.gestiones.items()}
            ),
        )
        done = Evaluacion(
            e, rho, resuelto.evaluado.resultados, resuelto.pedidos, leido.sin_cargar
        )  # fmt: skip
        return after, done

    return en_cuenta(conn, servicio.cuenta, "riesgo", trabajo)


def _velas(memoria: Memoria, nuevas: Iterable[SenalLeida]) -> list[Velas]:
    """The candles that an evaluation looks at, of those in memory."""
    pendientes = memoria.estado.pendientes.values() if memoria.estado is not None else ()
    pares = {_par(s.senal) for s in (*pendientes, *nuevas)}
    pares |= {_par(v.leida.senal) for v in memoria.vidas.values()}
    return [memoria.velas[par] for par in sorted(pares) if par in memoria.velas]


def _con_referencias(
    conn: psycopg.Connection, servicio: Servicio, leido: Leido, pares: Sequence[Par]
) -> Leido:
    lote = alimento.corte(conn, leido.rho)
    if lote is None:
        return replace(leido, referencias={par: (None, "sin_lote") for par in pares})
    found = {par: alimento.referencia(conn, lote, par, servicio.L, servicio.V) for par in pares}
    return replace(leido, lote=lote, referencias=found)


__all__ = [
    "Abierta",
    "Evaluacion",
    "Leido",
    "Memoria",
    "Pedido",
    "Perdida",
    "Resuelto",
    "Servicio",
    "a_juzgar",
    "evaluar_puente",
    "leida_de",
    "preparar",
    "recuperar",
    "resolver",
    "sin_decidir",
]
