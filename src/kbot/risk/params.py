"""The versioned set of risk parameters (spec 02 §6.9.3; values fixed in F4-E4, D22 and D30).

Nothing here has a default value. A parameter that a computation needs and does not find gives
the result ``parametro_ausente`` with its name, and the gate of F4-E3 rejects the entry.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Annotated, Any, Literal, NoReturn

from pydantic import AfterValidator, BaseModel, ConfigDict, model_validator

from kbot.core.jcs import canonicalize
from kbot.risk.quantize import significant_scale


def _rate(value: Decimal) -> Decimal:
    if not value.is_finite() or value < 0:
        raise ValueError("must be a finite decimal >= 0")
    if significant_scale(value) > 18:
        raise ValueError("at most 18 significant decimals")
    return value


class FrozenMap(dict):  # type: ignore[type-arg]
    """A dict that refuses every change, so a parameter set cannot drift from its fingerprint
    (F4E2-25)."""

    def _refuse(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("a parameter set is immutable")

    __setitem__ = __delitem__ = __ior__ = _refuse  # type: ignore[assignment]
    clear = pop = popitem = setdefault = update = _refuse  # type: ignore[assignment]


def _freeze(value: dict) -> FrozenMap:  # type: ignore[type-arg]
    return FrozenMap(value)


Rate = Annotated[Decimal, AfterValidator(_rate)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")


class SideValues(_Frozen):
    """A value per side: ``long`` (d = +1) and ``short`` (d = -1)."""

    long: Rate
    short: Rate

    def for_direction(self, direction: int) -> Decimal:
        return self.long if direction == 1 else self.short


class GTauPoint(_Frozen):
    tau_seconds: int
    g: Rate


class PairFee(_Frozen):
    """The public spot fee data of a pair from «Get All Tickers» (B29)."""

    taker_fee_rate: Rate
    taker_coefficient: Rate


class SpotFeeTable(_Frozen):
    """The versioned spot fee table of F4-E4: VIP 0 taker rates by class, and data per pair."""

    source: str
    fetched_at: str
    class_rates: Annotated[dict[Literal["A", "B", "C"], Rate], AfterValidator(_freeze)]
    pairs: Annotated[dict[str, PairFee], AfterValidator(_freeze)]


class RiskParameters(_Frozen):
    """D22 and D30, the spot fee table, the reservation lifetime and the execution delay."""

    version: str
    s_min: Rate
    kappa: Rate
    k_atr: Rate
    b_d: Annotated[dict[str, SideValues], AfterValidator(_freeze)]
    g_1m: Annotated[dict[str, Rate], AfterValidator(_freeze)]
    m_safe: Rate
    g_tau: tuple[GTauPoint, ...]
    g_val: Rate
    g_cont: Rate
    tau_fresh_seconds: int
    tau_max_seconds: int
    tau_indet_seconds: int
    w_rho_seconds: int
    c_min_pct: Rate
    t_max_seconds: Annotated[dict[str, int], AfterValidator(_freeze)]
    spot_fee_table: SpotFeeTable
    reservation_ttl_seconds: int
    tau_exec_seconds: int

    @model_validator(mode="after")
    def _check(self) -> RiskParameters:
        if self.kappa < 1:
            raise ValueError("kappa must be >= 1")
        if not 0 < self.tau_fresh_seconds < self.tau_max_seconds < self.tau_indet_seconds:
            raise ValueError("tau_fresh < tau_max < tau_indet, all positive")
        if not self.g_tau:
            raise ValueError("g_tau needs at least one point")
        previous: GTauPoint | None = None
        for point in self.g_tau:
            if point.tau_seconds < 0:
                raise ValueError("tau must be >= 0")
            if previous is not None and not (
                point.tau_seconds > previous.tau_seconds and point.g >= previous.g
            ):
                raise ValueError("g_tau: tau strictly increasing and g non-decreasing")
            previous = point
        if not 0 < self.c_min_pct <= 100:
            raise ValueError("c_min_pct must be in (0, 100]")
        if self.w_rho_seconds <= 0 or self.reservation_ttl_seconds <= 0:
            raise ValueError("windows and lifetimes must be positive")
        if self.tau_exec_seconds < 0:
            raise ValueError("tau_exec must be >= 0")
        if any(value <= 0 for value in self.t_max_seconds.values()):
            raise ValueError("t_max must be positive")
        return self

    def fingerprint(self) -> str:
        """SHA-256 (hex) of the RFC 8785 canonical JSON of the set."""
        return hashlib.sha256(canonicalize(self.model_dump())).hexdigest()

    def g_of_tau(self, tau_seconds: int) -> tuple[Decimal, bool]:
        """g(τ) as a step function upwards: the g of the first point with τ_j >= τ.

        Beyond the last point the last g is returned with ``False``: the value is
        ``tau_fuera_de_tabla`` and the estimate is only a lower bound (§6.9.10).
        """
        for point in self.g_tau:
            if point.tau_seconds >= tau_seconds:
                return point.g, True
        return self.g_tau[-1].g, False
