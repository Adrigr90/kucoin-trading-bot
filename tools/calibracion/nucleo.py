"""The core of the risk calibration: from the series of each instrument to the set (``02``
§6.11.4 to §6.11.6, §6.11.9 and §6.11.13). Pure: no file, no network, no clock.

* **Per instrument and source** (the recorder, and the development when it applies), every
  measured parameter with its population, samples and coverage; 80 % at least in each.
* **Whole or not at all:** an instrument enters the set only with every coverage and every
  statistic; else it has no key in any map, and the report says why.
* **g(tau), g_val and g_cont** are the largest of the instruments in the set, and the
  accumulated maximum in tau; ``g_val = g(tau_max)``, ``g_cont = g(tau_indet)``.
* **The minutes given by a rule** (§6.11.13) count only for g and g(tau); ``b_d`` and the ATR
  of ``k_ATR`` use the candles alone.
* **One rounding,** upwards to 6 decimals, only of the estimated values.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from functools import cached_property
from typing import Final

from tools.calibracion.estadisticos import (
    Coverage,
    Minuto,
    Quantile,
    Sample,
    coverage_of_minutes,
    coverage_of_windows,
    quantile,
    round_up_6,
)
from tools.calibracion.grabador import Coste, wilder_atr
from tools.calibracion.medidas import (
    P99,
    Dato,
    Punto,
    Vela,
    Ventanas,
    atr_ratio,
    b_d,
    basis,
    k_atr,
    kappa,
    puntos,
    range_samples,
    s_min,
)

#: The points of g(tau) in seconds (§6.11.5).
TAUS: Final = (60, 120, 300, 900, 3600, 14400)
TAU_MAX: Final = 60
TAU_INDET: Final = 900


@dataclass(frozen=True)
class Fuente:
    """One source of one instrument, minute by minute over its window: what it has of each one,
    and whether it is ``no_elegible``."""

    datos: Sequence[Dato]
    excluded: Sequence[bool]

    @cached_property
    def puntos(self) -> list[Vela | Punto | None]:
        """What each minute gives to g and g(tau)."""
        return puntos(self.datos)

    @cached_property
    def velas(self) -> list[Vela | None]:
        """The candles alone."""
        return [d if isinstance(d, Vela) else None for d in self.datos]

    def states(self) -> list[Minuto]:
        return [
            Minuto.NO_ELEGIBLE if x else Minuto.MUESTRA if p is not None else Minuto.SIN_MUESTRA
            for p, x in zip(self.puntos, self.excluded, strict=True)
        ]


@dataclass(frozen=True)
class Entrada:
    """What the calibration has of one instrument."""

    market: str
    symbol: str
    grabador: Fuente
    desarrollo: Fuente | None  # None: the development does not apply (no population)
    marks: Sequence[Fraction | None] = ()  # of the recorder
    costs: Sequence[Coste] = ()
    marks_desarrollo: Sequence[Fraction | None] | None = None  # None: its history has none


@dataclass(frozen=True)
class Reglas:
    """How much a row of g or g(tau) rests on the rules of §6.11.13: information, not a gate."""

    con: Mapping[str, int]  # its samples with some minute given by each rule
    sin_reglas: int  # and those without any
    valor: Fraction | None  # the quantile of these alone


@dataclass(frozen=True)
class Medida:
    """One row of the coverage matrix (§6.11.4): parameter, source, horizon."""

    parameter: str
    source: str
    horizon: int | None
    coverage: Coverage
    value: Fraction | None
    reason: str | None
    reglas: Reglas | None = None

    @property
    def good(self) -> bool:
        return self.coverage.enough and self.value is not None


@dataclass
class Resultado:
    """The values of one instrument, exact, and the matrix of its coverages."""

    market: str
    symbol: str
    medidas: list[Medida] = field(default_factory=list)
    g_1m: Fraction | None = None
    g_tau: dict[int, Fraction] = field(default_factory=dict)
    b_d: tuple[Fraction, Fraction] | None = None
    s_min: Fraction | None = None
    kappa: Fraction | None = None
    k_atr: Fraction | None = None

    @property
    def inside(self) -> bool:
        return bool(self.medidas) and all(m.good for m in self.medidas)

    @property
    def why_outside(self) -> list[str]:
        return [
            f"{m.parameter} {m.source}{'' if m.horizon is None else f' {m.horizon} s'}: "
            + (m.reason or "cobertura insuficiente")
            for m in self.medidas
            if not m.good
        ]


def _add(
    result: Resultado,
    name: str,
    source: str,
    horizon: int | None,
    cov: Coverage,
    q: Quantile,
    reglas: Reglas | None = None,
) -> Fraction | None:
    reason = q.reason if q.value is None else None if cov.enough else "cobertura insuficiente"
    result.medidas.append(Medida(name, source, horizon, cov, q.value, reason, reglas))
    return q.value if cov.enough else None


def _rules(found: Ventanas, q: Quantile) -> Reglas:
    alone = q if len(found.limpias) == len(found.muestras) else quantile(found.limpias, P99)
    return Reglas(found.con, len(found.limpias), alone.value)


def _ranges(
    result: Resultado, entrada: Entrada, k: int, name: str, horizon: int
) -> Fraction | None:
    values = []
    sources = [("grabador", entrada.grabador)]
    if entrada.desarrollo is not None:
        sources.append(("desarrollo", entrada.desarrollo))
    for source, fuente in sources:
        found = range_samples(fuente.puntos, fuente.excluded, k)
        cov = coverage_of_windows(fuente.states(), k)
        q = quantile(found.muestras, P99)
        values.append(_add(result, name, source, horizon, cov, q, _rules(found, q)))
    if any(v is None for v in values):
        return None
    return max(v for v in values if v is not None)


def measure(entrada: Entrada) -> Resultado:
    """Every parameter of one instrument, exact, with its coverage per source and horizon."""
    result = Resultado(entrada.market, entrada.symbol)
    result.g_1m = _ranges(result, entrada, 1, "g", 60)
    for tau in TAUS:
        value = _ranges(result, entrada, tau // 60, "g_tau", tau)
        if value is not None:
            result.g_tau[tau] = value
    rec = entrada.grabador
    population = coverage_of_minutes(rec.states()).population
    if entrada.market == "FUTURES":
        sides: dict[int, list[Fraction | None]] = {1: [], -1: []}
        sources = [("grabador", rec, entrada.marks)]
        if entrada.desarrollo is not None and entrada.marks_desarrollo is not None:
            sources.append(("desarrollo", entrada.desarrollo, entrada.marks_desarrollo))
        for source, fuente, marks in sources:
            pairs = [
                (c.close, m)
                for c, m, x in zip(fuente.velas, marks, fuente.excluded, strict=True)
                if c is not None and m is not None and not x
            ]
            cov = Coverage(len(pairs), coverage_of_minutes(fuente.states()).population)
            for direction, values in sides.items():
                q = b_d(basis(last, mark, direction) for last, mark in pairs)
                side = "b_d largo" if direction == 1 else "b_d corto"
                values.append(_add(result, side, source, None, cov, q))
        # as g: the greater of its sources, and with one without it there is none
        known = {d: [v for v in values if v is not None] for d, values in sides.items()}
        if all(len(known[d]) == len(sources) for d in sides):
            result.b_d = (max(known[1]), max(known[-1]))
    costs: list[Sample] = [c.cost for c in entrada.costs if not rec.excluded[c.minute]]
    cov = Coverage(len(costs), population)
    result.s_min = _add(result, "s_min", "grabador", None, cov, s_min(costs))
    result.kappa = _add(result, "kappa", "grabador", None, cov, kappa(costs))
    atr = wilder_atr(rec.velas)
    ratios: list[Sample] = []
    for c in entrada.costs:
        value = atr[c.minute]
        if rec.excluded[c.minute] or value is None:
            continue
        ratio = atr_ratio(c.cost, value, c.mid)
        if ratio is not None:
            ratios.append(ratio)
    result.k_atr = _add(
        result, "k_atr", "grabador", None, Coverage(len(ratios), population), k_atr(ratios)
    )
    return result


@dataclass(frozen=True)
class Global:
    """The values for the whole account, from the instruments in the set."""

    g_tau: tuple[tuple[int, Decimal], ...]
    g_val: Decimal
    g_cont: Decimal


def global_values(inside: Sequence[Resultado]) -> Global | None:
    """g(tau): per point, the largest of the set, then the accumulated maximum; rounded up."""
    if not inside:
        return None
    points = []
    running = Fraction(0)
    for tau in TAUS:
        running = max(running, *(r.g_tau[tau] for r in inside))
        points.append((tau, round_up_6(running)))
    values = dict(points)
    return Global(tuple(points), values[TAU_MAX], values[TAU_INDET])


def rounded(results: Sequence[Resultado]) -> Mapping[str, dict[str, object]]:
    """The maps per instrument of the set, rounded up to 6 decimals, sorted by symbol."""
    inside = sorted((r for r in results if r.inside), key=lambda r: r.symbol)
    maps: dict[str, dict[str, object]] = {
        "g_1m": {},
        "s_min": {},
        "kappa": {},
        "k_atr": {},
        "b_d": {},
    }
    for r in inside:
        for name in ("g_1m", "s_min", "kappa", "k_atr"):
            maps[name][r.symbol] = round_up_6(getattr(r, name))
        if r.market == "FUTURES" and r.b_d is not None:
            maps["b_d"][r.symbol] = {"long": round_up_6(r.b_d[0]), "short": round_up_6(r.b_d[1])}
    return maps
