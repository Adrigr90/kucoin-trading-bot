"""From the signals to the entry intents, in each evaluation (02 §7.4.2 to §7.4.5).

* **An evaluation** reads, at ``rho_n``, what has ``recorded_at`` at or before its cut, and
  counts only if ``rho_n`` is within its tolerance. A lost one decides nothing.
* **Each pending signal is walked** with what it read (``recorrido.recorrer``), the candles of
  its instrument kept in ``velas.Velas``: it stays pending, or ends once: an expiry, or a
  decision at ``D = X``.
* **A signal is looked at for** ``VIGENCIA`` after its ``D_s`` (§7.5.17). One that still waits
  for a minute when that time is over ends as ``sin_resolver``: it never executes nor occupies.
* **Each decision instant X is judged once,** in ``E*(X)``. Known in a later evaluation, the
  decision is ``tarde``; with ``E*(X)`` lost, ``no_evaluada``. Neither executes nor occupies.
* **The entry checks of the F3** are made at ``rho_n`` with ``P_ref``, the last released
  last: ``sin_referencia`` without one, ``precio_pasado`` with the stop or the target already
  passed.
* **The combiner of the F3, unchanged,** on the eligible set of each instrument and X, in
  order of X, with the occupation from X to its liberation (§7.4.5).
* **The entry intent** is the F4 contract (``kbot.risk.gate.Intent``), with its deterministic
  key (``entrada``, signal_id), its admission deadline ``A(X)`` and ``r_est`` apart.

Pure: the same state and reading give the same results, intents and record."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import MappingProxyType

from kbot.core.decimal import accounting
from kbot.puente.calendario import Calendario
from kbot.puente.recorrido import Manifiesto, recorrer
from kbot.puente.velas import Velas, Vistas
from kbot.risk.gate import Intent
from kbot.strategies.combiner import combine
from kbot.strategies.ficha import Ficha
from kbot.strategies.rules import Decision, Outcome, Signal

Instrumento = tuple[str, str]  # (market, symbol)
# How long a signal is looked at, from its D_s (§7.5.17): svc-strategy recovers whole days, those
# that touch the last 48 h (§12.6.4), so it may write one of almost 72 h before.
VIGENCIA = timedelta(hours=73)


class PuenteError(ValueError):
    """Inputs the bridge cannot use."""


@dataclass(frozen=True, slots=True)
class Version:
    """The version a signal was made with (§12.6.1) and its version for the risk
    (§6.11.12)."""

    family: str
    params_hash: str
    code_commit: str
    riesgo: str


@dataclass(frozen=True, slots=True)
class SenalLeida:
    signal_id: str
    senal: Signal
    version: Version
    recorded_at: datetime


@dataclass(frozen=True, slots=True)
class Referencia:
    """P_ref: the last released last at rho_n (§7.2.2), with its observation."""

    precio: Decimal
    tau: datetime
    t_lib: datetime


@dataclass(frozen=True, slots=True)
class Lado:
    """What an evaluation reads of one instrument: its candles, read up to the cut."""

    velas: Velas
    referencia: Referencia | None = None
    # The liberations known at rho_n: the entry key and its instant (§7.4.5).
    liberaciones: Mapping[str, datetime] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Lectura:
    e: datetime
    rho: datetime
    senales: tuple[SenalLeida, ...]
    lados: Mapping[Instrumento, Lado]


@dataclass(frozen=True, slots=True)
class Resultado:
    """The terminal result of a signal: its state, D, the evaluation it ended in and, for a
    decision, E*(X), with P_ref and r_est when it was checked. A ``sin_resolver`` has neither D
    nor decision."""

    signal_id: str
    estado: str
    d: datetime | None
    evaluacion: datetime
    decision: Decision | None
    juicio: datetime | None = None
    referencia: Referencia | None = None
    r_est: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Entrada:
    clave: str
    intent: Intent
    plazo: datetime  # A(X)
    r_est: Decimal
    referencia: Referencia


@dataclass(frozen=True, slots=True)
class Ocupacion:
    clave: str
    desde: datetime  # X, included
    hasta: datetime | None = None  # the liberation, excluded; None while unknown


@dataclass(frozen=True, slots=True)
class Terminal:
    estado: str
    d_s: datetime


@dataclass(frozen=True, slots=True)
class EstadoPuente:
    """What an evaluation leaves for the next ones, and only what they can still ask for. With
    the cut of ``ultima``: every signal that waits; the results and the valid evaluations of the
    last ``VIGENCIA``; and the occupations without a liberation at or before it."""

    pendientes: Mapping[str, SenalLeida] = field(default_factory=dict)
    terminales: Mapping[str, Terminal] = field(default_factory=dict)  # by signal_id
    validas: frozenset[datetime] = frozenset()
    ocupaciones: Mapping[Instrumento, tuple[Ocupacion, ...]] = field(default_factory=dict)
    ultima: datetime | None = None


@dataclass(frozen=True, slots=True)
class Registro:
    """The record of an evaluation (§7.4.2): what replay uses."""

    e: datetime
    rho: datetime
    corte: datetime
    valida: bool
    senales: tuple[str, ...] = ()
    # Per instrument, what the frames of its signals were made of, by window, and the minutes
    # of their pending candles without a visible terminal state (its negative resolutions).
    vistas: Mapping[Instrumento, tuple[Vistas, ...]] = field(default_factory=dict)
    faltan: Mapping[Instrumento, tuple[datetime, ...]] = field(default_factory=dict)
    # Per instrument and X judged, the eligible set: its signal_ids.
    elegibles: tuple[tuple[Instrumento, datetime, tuple[str, ...]], ...] = ()
    # Per position managed in this evaluation, the manifest of its reading (F5E4B-04), added
    # with ``gestion.registrar``.
    posiciones: tuple[tuple[str, Manifiesto], ...] = ()


@dataclass(frozen=True, slots=True)
class Evaluado:
    estado: EstadoPuente
    resultados: tuple[Resultado, ...]
    entradas: tuple[Entrada, ...]
    registro: Registro


def clave_entrada(signal_id: str) -> str:
    """The deterministic key of the entry of a signal (§7.4.7)."""
    if not signal_id or ":" in signal_id:
        raise PuenteError(f"{signal_id!r}: a signal_id without ':'")
    return f"entrada:{signal_id}"


def evaluar(
    estado: EstadoPuente,
    lectura: Lectura,
    fichas: Mapping[tuple[str, str, str], Ficha],
    calendario: Calendario,
) -> Evaluado:
    """One evaluation of the signals: ``fichas`` by (family, params_hash, code_commit)."""
    e, rho = lectura.e, lectura.rho
    corte = calendario.corte(e)
    if estado.ultima is not None and e <= estado.ultima:
        raise PuenteError(f"{e}: an evaluation after the last one, {estado.ultima}")
    if not calendario.valida(e, rho):
        lost = Registro(e, rho, corte, False)
        return Evaluado(replace(estado, ultima=e), (), (), lost)
    limite = corte - VIGENCIA
    pendientes = dict(estado.pendientes)
    for leida in sorted(lectura.senales, key=lambda s: s.signal_id):
        if leida.recorded_at > corte:
            raise PuenteError(f"{leida.signal_id}: a signal beyond the cut is not visible")
        if leida.senal.at < limite:
            raise PuenteError(f"{leida.signal_id}: a signal of {leida.senal.at} is not read")
        if leida.signal_id not in estado.terminales:
            pendientes.setdefault(leida.signal_id, leida)
    d_s = {signal_id: leida.senal.at for signal_id, leida in pendientes.items()}
    ocupaciones = _liberadas(estado.ocupaciones, lectura.lados)
    resultados: list[Resultado] = []
    candidatos: dict[tuple[Instrumento, datetime], list[tuple[SenalLeida, Decision]]] = defaultdict(
        list
    )
    vistas: dict[Instrumento, dict[datetime, Vistas]] = defaultdict(dict)
    faltan: dict[Instrumento, set[datetime]] = defaultdict(set)
    for signal_id in sorted(pendientes):
        leida = pendientes[signal_id]
        inst = (leida.senal.market, leida.senal.symbol)
        velas = _lado(lectura, inst).velas
        if velas.corte != corte:
            raise PuenteError(f"{inst}: its candles were read up to {velas.corte}, not {corte}")
        walk = recorrer(_ficha(fichas, leida.version), leida.senal, velas)
        faltan[inst].update(walk.faltan)
        if walk.vistas is not None:
            vistas[inst][walk.vistas.desde] = walk.vistas
        if walk.decision is None:
            if leida.senal.at < limite:  # its time is over: nobody will know its decision
                del pendientes[signal_id]
                resultados.append(Resultado(signal_id, "sin_resolver", None, e, None))
            continue
        del pendientes[signal_id]
        decision = walk.decision
        if decision.outcome is not Outcome.DECISION:
            resultados.append(
                Resultado(signal_id, decision.outcome.value, decision.at, e, decision)
            )
            continue
        x = decision.at
        juicio = calendario.juicio(x)
        if juicio > e:
            raise PuenteError(f"{signal_id}: a decision at {x} beyond the cut {corte}")
        if juicio < e:
            late = "tarde" if juicio in estado.validas else "no_evaluada"
            resultados.append(Resultado(signal_id, late, x, e, decision, juicio))
            continue
        candidatos[(inst, x)].append((leida, decision))
    entradas: list[Entrada] = []
    elegibles: list[tuple[Instrumento, datetime, tuple[str, ...]]] = []
    for (inst, x), group in sorted(candidatos.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        referencia = _lado(lectura, inst).referencia
        eligible: list[tuple[SenalLeida, Decision]] = []
        for leida, decision in sorted(group, key=lambda g: g[0].signal_id):
            filtro = _filtro(_ficha(fichas, leida.version), leida.senal, decision, referencia)
            if filtro is not None:
                resultados.append(Resultado(leida.signal_id, filtro, x, e, decision, e, referencia))
            else:
                eligible.append((leida, decision))
        elegibles.append((inst, x, tuple(leida.signal_id for leida, _ in eligible)))
        if not eligible:
            continue
        occupied = any(
            o.desde <= x and (o.hasta is None or o.hasta > x) for o in ocupaciones.get(inst, ())
        )
        verdict = combine([d for _, d in eligible], occupied=occupied)
        by_decision = {id(d): leida for leida, d in eligible}
        if referencia is None:  # the filter refused every decision without one
            raise PuenteError(f"{inst}: eligible decisions without P_ref")
        for decision, refusal in verdict.refused:
            leida = by_decision[id(decision)]
            r_est = _r_est(decision, referencia)
            resultados.append(
                Resultado(leida.signal_id, refusal.value, x, e, decision, e, referencia, r_est)
            )
        if verdict.chosen is not None:
            leida = by_decision[id(verdict.chosen)]
            entrada = _entrada(leida, verdict.chosen, referencia, rho, calendario)
            entradas.append(entrada)
            resultados.append(
                Resultado(
                    leida.signal_id,
                    "decidida",
                    x,
                    e,
                    verdict.chosen,
                    e,
                    referencia,
                    entrada.r_est,
                )
            )
            ocupaciones[inst] = (*ocupaciones.get(inst, ()), Ocupacion(entrada.clave, x))
    terminales = dict(estado.terminales)
    for r in resultados:
        if r.signal_id in terminales:
            raise PuenteError(f"{r.signal_id}: a signal ends once")
        terminales[r.signal_id] = Terminal(r.estado, d_s[r.signal_id])
    nuevo = EstadoPuente(
        MappingProxyType(pendientes),
        MappingProxyType({s: t for s, t in terminales.items() if t.d_s >= limite}),
        frozenset(v for v in estado.validas if v >= limite) | {e},
        MappingProxyType(
            {
                inst: kept
                for inst, occ in sorted(ocupaciones.items())
                # a later evaluation judges an X after this cut
                if (kept := tuple(o for o in occ if o.hasta is None or o.hasta > corte))
            }
        ),
        e,
    )
    registro = Registro(
        e,
        rho,
        corte,
        True,
        tuple(sorted({s.signal_id for s in lectura.senales})),
        MappingProxyType({i: tuple(v[k] for k in sorted(v)) for i, v in sorted(vistas.items())}),
        MappingProxyType({i: tuple(sorted(v)) for i, v in sorted(faltan.items()) if v}),
        tuple(elegibles),
    )
    ordered = tuple(sorted(resultados, key=lambda r: r.signal_id))
    return Evaluado(nuevo, ordered, tuple(entradas), registro)


def _lado(lectura: Lectura, inst: Instrumento) -> Lado:
    try:
        return lectura.lados[inst]
    except KeyError:
        raise PuenteError(f"{inst}: the reading has nothing of this instrument") from None


def _ficha(fichas: Mapping[tuple[str, str, str], Ficha], v: Version) -> Ficha:
    try:
        return fichas[(v.family, v.params_hash, v.code_commit)]
    except KeyError:
        raise PuenteError(f"{v}: no card for this version") from None


def _liberadas(
    ocupaciones: Mapping[Instrumento, tuple[Ocupacion, ...]], lados: Mapping[Instrumento, Lado]
) -> dict[Instrumento, tuple[Ocupacion, ...]]:
    """Each occupation with its liberation, once it is known (§7.4.5)."""
    out: dict[Instrumento, tuple[Ocupacion, ...]] = {}
    for inst, occ in ocupaciones.items():
        known = lados[inst].liberaciones if inst in lados else {}
        out[inst] = tuple(
            replace(o, hasta=known[o.clave]) if o.hasta is None and o.clave in known else o
            for o in occ
        )
    return out


def _exact(value: float) -> Decimal:
    return Decimal.from_float(value)  # the exact Decimal of the float, of any scale (§6.10.4)


def _filtro(
    ficha: Ficha, senal: Signal, decision: Decision, referencia: Referencia | None
) -> str | None:
    """The entry checks of the F3 at rho_n with P_ref (§7.4.4): None if they pass."""
    if referencia is None:
        return "sin_referencia"
    if decision.stop is None:
        raise PuenteError(f"{senal}: a decision without its stop")
    d, p_ref, stop = senal.direction, referencia.precio, _exact(decision.stop)
    if stop <= 0 or not _beyond(d, p_ref, stop):
        return "precio_pasado"
    target = ficha.entry_target(senal, float(p_ref), decision.stop)
    if target is not None:
        t_ref = _exact(target)
        if t_ref <= 0 or not _beyond(d, t_ref, p_ref):
            return "precio_pasado"
    return None


def _beyond(d: int, a: Decimal, b: Decimal) -> bool:
    """d (a - b) > 0, exactly."""
    return a > b if d == 1 else a < b


def _r_est(decision: Decision, referencia: Referencia) -> Decimal:
    if decision.stop is None:
        raise PuenteError("a decision without its stop")
    stop = _exact(decision.stop)
    with accounting():
        return decision.signal.direction * (referencia.precio - stop)


def _entrada(
    leida: SenalLeida,
    decision: Decision,
    referencia: Referencia,
    rho: datetime,
    calendario: Calendario,
) -> Entrada:
    if decision.stop is None:
        raise PuenteError("a decision without its stop")
    senal, v = leida.senal, leida.version
    clave = clave_entrada(leida.signal_id)
    intent = Intent(
        intent_id=clave,
        kind="entrada",
        origin="estrategia",
        created_at=rho,
        family=v.family,
        strategy_version=v.riesgo,
        signal_id=leida.signal_id,
        symbol=senal.symbol,
        direction=senal.direction,
        stop=_exact(decision.stop),
    )
    return Entrada(
        clave, intent, calendario.plazo(decision.at), _r_est(decision, referencia), referencia
    )


__all__ = [
    "VIGENCIA",
    "Entrada",
    "EstadoPuente",
    "Evaluado",
    "Instrumento",
    "Lado",
    "Lectura",
    "Ocupacion",
    "PuenteError",
    "Referencia",
    "Registro",
    "Resultado",
    "SenalLeida",
    "Terminal",
    "Version",
    "clave_entrada",
    "evaluar",
]
