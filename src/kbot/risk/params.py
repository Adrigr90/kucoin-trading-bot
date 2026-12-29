"""The versioned set of risk parameters (spec 02 §6.9.3; values fixed in F4-E4, D22 and D30).

Nothing here has a default value. A parameter that a computation needs and does not find gives
the result ``parametro_ausente`` with its name, and the gate of F4-E3 rejects the entry.

Since F4-E4 (§6.11.9) a set covers a list of instruments, the keys of its maps per instrument,
which all have the same keys (``b_d``, those of Futures among them): an instrument is in the set
whole or not at all. ``t_max`` goes by family and strategy version, and a version never takes
the horizon of another.

In ``kbot.risk`` a strategy version is always its **version for the risk** (§6.11.12, F4E4-17):
``<code identity>+<hash of the parameters>`` (``kbot.strategies.version.risk_version``), the
one under which ``T_max`` was measured. The service that builds an intent, a position or a
reservation converts the version of the signal (``<commit>+<hash>``, §12.3.3) with
``risk_version_of``; publishing a set does not change it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from kbot.core.jcs import canonicalize
from kbot.risk.quantize import significant_scale

if TYPE_CHECKING:
    from kbot.risk.snapshot import Snapshot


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
RatesBySymbol = Annotated[dict[str, Rate], AfterValidator(_freeze)]
SecondsByVersion = Annotated[dict[str, int], AfterValidator(_freeze)]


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
    """D22 and D30, the spot fee table, the reservation lifetime and the execution delay.

    ``exchange`` is the one whose data gave them (02 §7.12.6). KuCoin's is not written: its sets
    were approved before there was another, and keep their text and their fingerprint."""

    version: str
    exchange: Literal["kucoin", "kraken"] = "kucoin"
    s_min: RatesBySymbol
    kappa: RatesBySymbol
    k_atr: RatesBySymbol
    b_d: Annotated[dict[str, SideValues], AfterValidator(_freeze)]
    g_1m: RatesBySymbol
    m_safe: Rate
    g_tau: tuple[GTauPoint, ...]
    g_val: Rate
    g_cont: Rate
    tau_fresh_seconds: int
    tau_max_seconds: int
    tau_indet_seconds: int
    w_rho_seconds: int
    c_min_pct: Rate
    # family -> version for the risk -> seconds (F4E4-08, F4E4-17)
    t_max_seconds: Annotated[dict[str, SecondsByVersion], AfterValidator(_freeze)]
    spot_fee_table: SpotFeeTable
    reservation_ttl_seconds: int
    tau_exec_seconds: int

    @model_validator(mode="after")
    def _check(self) -> RiskParameters:
        if any(value < 1 for value in self.kappa.values()):
            raise ValueError("kappa must be >= 1")
        symbols = set(self.g_1m)
        if any(set(m) != symbols for m in (self.s_min, self.kappa, self.k_atr)):
            raise ValueError("g_1m, s_min, kappa and k_atr must cover the same instruments")
        if not set(self.b_d) <= symbols:
            raise ValueError("b_d can only cover instruments of the set")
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
        if any(s <= 0 for versions in self.t_max_seconds.values() for s in versions.values()):
            raise ValueError("t_max must be positive")
        return self

    @model_serializer(mode="wrap")
    def _without_the_first(self, dump: SerializerFunctionWrapHandler) -> dict[str, Any]:
        found: dict[str, Any] = dump(self)
        if self.exchange == "kucoin":
            del found["exchange"]
        return found

    def covers(self, symbol: str) -> bool:
        """Whether ``symbol`` is one of the instruments of the set (§6.11.4)."""
        return symbol in self.g_1m

    def t_max_for(self, family: str, strategy_version: str | None) -> int | None:
        """``T_max`` of the family in that version for the risk; never the one of another."""
        if strategy_version is None:
            return None
        return self.t_max_seconds.get(family, {}).get(strategy_version)

    def uncovered(self, snapshot: Snapshot) -> tuple[str, ...]:
        """Each life of ``snapshot`` that this set does not cover (§6.11.8): a position, an entry
        reservation still alive at ``snapshot.at`` or dust whose instrument is not in the set, and
        a Futures position or reservation whose family and version have no ``T_max``. The F5
        only changes to this set when the list is empty."""
        futures = {i.symbol for i in snapshot.instruments if i.market == "FUTURES"}
        found: list[str] = []

        def instrument(kind: str, ident: str, symbol: str) -> None:
            if not self.covers(symbol) or (symbol in futures and symbol not in self.b_d):
                found.append(f"{kind} {ident}: instrumento {symbol} fuera del conjunto")

        def horizon(kind: str, ident: str, family: str, version: str) -> None:
            if self.t_max_for(family, version) is None:
                found.append(f"{kind} {ident}: sin t_max para {family} {version}")

        for spot in snapshot.spot_positions:
            instrument("posicion", spot.position_id, spot.symbol)
        for position in snapshot.futures_positions:
            instrument("posicion", position.position_id, position.symbol)
            horizon("posicion", position.position_id, position.family, position.strategy_version)
        for reservation in snapshot.reservations:
            if reservation.kind != "entrada" or reservation.expires_at <= snapshot.at:
                continue
            instrument("reserva", reservation.reservation_id, reservation.symbol)
            if reservation.symbol in futures:
                horizon(
                    "reserva",
                    reservation.reservation_id,
                    reservation.family,
                    reservation.strategy_version,
                )
        for dust in snapshot.dust:
            instrument("polvo", dust.asset, dust.symbol)
        return tuple(found)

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


class NotApproved(Exception):
    """The set is not one of the approved versions: nothing is loaded (§6.11.8)."""


@dataclass(frozen=True)
class Approval:
    """One version of ``aprobados.json``: the commit of the verdict and, since F5-E5, the
    fingerprint of the record of its calibration (§6.11.8, §7.5.9)."""

    commit: str
    record_sha256: str | None


def approved_set(raw: bytes, listing: bytes) -> tuple[RiskParameters, Approval]:
    """The set whose canonical JSON is ``raw`` and its approval in ``listing``, the content of
    ``aprobados.json``; anything else raises ``NotApproved`` (§6.11.8)."""
    try:
        params = RiskParameters.model_validate_json(raw)
    except ValueError as error:
        raise NotApproved(f"not a valid parameter set: {error}") from error
    if canonicalize(params.model_dump()) != raw:
        raise NotApproved("not the canonical JSON of its set")
    fingerprint = params.fingerprint()
    try:
        listed = json.loads(listing.decode("utf-8"))["aprobados"]
    except (ValueError, KeyError, TypeError) as error:
        raise NotApproved("unreadable list of approvals") from error
    if not isinstance(listed, list):
        raise NotApproved("unreadable list of approvals")
    matches = [
        entry
        for entry in listed
        if isinstance(entry, dict)
        and entry.get("version") == params.version
        and entry.get("huella") == fingerprint
        and isinstance(entry.get("dictamen"), str)
        and entry["dictamen"]
    ]
    if len(matches) != 1:
        raise NotApproved(
            f"version {params.version} with fingerprint {fingerprint} is not approved exactly once"
        )
    record = matches[0].get("huella_registro")
    return params, Approval(matches[0]["dictamen"], record if isinstance(record, str) else None)


def load_approved(set_path: Path, approved_path: Path) -> RiskParameters:
    """The parameter set of ``set_path`` if, and only if, it is approved (§6.11.8).

    The file must be exactly the canonical JSON of a valid ``RiskParameters`` (RFC 8785), and
    its fingerprint must be listed in ``approved_path`` (``config/riesgo/aprobados.json``) for
    its version, with the commit of the reviewer's verdict. Anything else raises
    ``NotApproved``: without parameters there are no entries, never a default set.
    """
    raw = set_path.read_bytes()
    try:
        listing = approved_path.read_bytes()
    except OSError as error:
        raise NotApproved(f"{approved_path.name}: unreadable list of approvals") from error
    try:
        return approved_set(raw, listing)[0]
    except NotApproved as error:
        raise NotApproved(f"{set_path.name}: {error}") from error
