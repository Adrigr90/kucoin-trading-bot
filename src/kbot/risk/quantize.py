"""Quantization points and the persistable trace of the risk library (spec 02 §6.9.4).

Two kinds of values:

* **Quantized primitives** (quotients, rates, prices and quantities) are rounded where they are
  computed, in their declared direction, and everything else consumes them already rounded.
* **Derived magnitudes** are computed exactly from the primitives and the snapshot, and each one
  is rounded once, from its own exact expression (F4E2-04).

Every rounding that changes a value is kept as a ``TraceRounding``. Its ``exact`` field is exact
text of any scale, or an exact fraction for a quotient, because the canonical amount form of
§5.7 refuses more than 18 decimals (F4E2-02).
"""

from __future__ import annotations

import dataclasses
import functools
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from math import gcd

from pydantic import BaseModel

from kbot.core.clock import to_rfc3339
from kbot.core.decimal import RoundingEvent, accounting, quantize_to_step, to_canonical


def exact[**P, R](function: Callable[P, R]) -> Callable[P, R]:
    """Run ``function`` in the accounting context of §5.7: precision 80, ``Inexact`` trapped."""

    @functools.wraps(function)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with accounting():
            return function(*args, **kwargs)

    return wrapper


UP = ROUND_CEILING
DOWN = ROUND_FLOOR
SCALE_18 = Decimal("1E-18")


def significant_scale(value: Decimal) -> int:
    """Decimals that carry a significant digit: ``18.18487...0685000000`` has 18 (F4E2-17)."""
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("value must be finite")
    mantissa = int("".join(map(str, digits)) or "0")
    if mantissa == 0:
        return 0
    while mantissa % 10 == 0:
        mantissa //= 10
        exponent += 1
    return -exponent if exponent < 0 else 0


def exact_text(value: Decimal) -> str:
    """Exact decimal text of a finite value, of any scale, without exponent or trailing zeros."""
    if not value.is_finite():
        raise ValueError("value must be finite")
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("-0", ""):
        return "0"
    return text


@dataclass(frozen=True, slots=True)
class TraceRounding:
    """One rounding at a declared point, in a form that can always be stored."""

    reason: str
    exact: str
    result: Decimal
    step: Decimal
    rounding: str

    def to_json(self) -> dict[str, str]:
        return {
            "reason": self.reason,
            "exact": self.exact,
            "result": to_canonical(self.result),
            "step": to_canonical(self.step),
            "rounding": self.rounding,
        }


@dataclass
class Trace:
    """The roundings of one computation, in the order they happened."""

    roundings: list[TraceRounding] = field(default_factory=list)

    def add(self, event: TraceRounding) -> None:
        self.roundings.append(event)

    def to_json(self) -> list[dict[str, str]]:
        return [event.to_json() for event in self.roundings]


def to_record(value: object, name: str = "") -> object:
    """A result as JSON-ready data for F4-E3 to store as it is (F4-A11, F4E2-16, F4E2-23).

    Operating amounts go in the canonical form of §5.7, which refuses more than 18 decimals; a
    field whose name ends in ``_exact`` is a diagnostic and goes as exact text of any scale.
    """
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, Decimal):
        return exact_text(value) if name.endswith("_exact") else to_canonical(value)
    if isinstance(value, datetime):
        return to_rfc3339(value)
    if isinstance(value, TraceRounding):
        return value.to_json()
    if isinstance(value, BaseModel):
        # a model may name fields that are exact sources of any scale (``EXACT_FIELDS``), or
        # indicators in floating point (``BINARY_FIELDS``), which go as the exact text of their
        # binary value; any other float is refused
        exact_fields = getattr(type(value), "EXACT_FIELDS", frozenset())
        binary_fields = getattr(type(value), "BINARY_FIELDS", frozenset())
        return {
            name: exact_text(Decimal.from_float(getattr(value, name)))
            if name in binary_fields
            else to_record(getattr(value, name), f"{name}_exact" if name in exact_fields else name)
            for name in type(value).model_fields
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_record(getattr(value, f.name), f.name) for f in dataclasses.fields(value)
        }
    if isinstance(value, tuple | list):
        return [to_record(item, name) for item in value]
    if isinstance(value, dict):
        return {str(key): to_record(item, str(key)) for key, item in value.items()}
    raise TypeError(f"cannot record {type(value).__name__}")


def quantize(value: Decimal, step: Decimal, rounding: str, *, reason: str, trace: Trace) -> Decimal:
    """Round an exact decimal to a multiple of ``step`` and record the rounding if it changed it."""

    def record(event: RoundingEvent) -> None:
        trace.add(
            TraceRounding(
                reason=event.reason,
                exact=exact_text(event.original),
                result=event.result,
                step=event.step,
                rounding=event.rounding,
            )
        )

    return quantize_to_step(value, step, rounding, reason=reason, recorder=record)


def up18(value: Decimal, *, reason: str, trace: Trace) -> Decimal:
    return quantize(value, SCALE_18, UP, reason=reason, trace=trace)


def down18(value: Decimal, *, reason: str, trace: Trace) -> Decimal:
    return quantize(value, SCALE_18, DOWN, reason=reason, trace=trace)


def directed_quotient(
    numerator: Decimal,
    denominator: Decimal,
    step: Decimal,
    rounding: str,
    *,
    reason: str,
    trace: Trace,
) -> Decimal:
    """``numerator / denominator`` rounded to a multiple of ``step``, with exact integer arithmetic.

    The only division of the package. A quotient that is not exact is recorded with its exact
    value as a reduced fraction.
    """
    if rounding not in (UP, DOWN):
        raise ValueError("a directed quotient rounds up or down")
    for name, value in (("numerator", numerator), ("denominator", denominator), ("step", step)):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite")
    if denominator == 0:
        raise ZeroDivisionError(reason)
    if step <= 0:
        raise ValueError("step must be positive")
    scale = max(_scale(numerator), _scale(denominator), _scale(step))
    num = _scaled(numerator, scale)
    den = _scaled(denominator, scale)
    stp = _scaled(step, scale)
    if den < 0:
        num, den = -num, -den
    # multiple = round(num / den / (stp / 10**scale)) = round(num * 10**scale / (den * stp))
    top = num * 10**scale
    bottom = den * stp
    multiple = -((-top) // bottom) if rounding == UP else top // bottom
    result = Decimal(f"{multiple * stp}E-{scale}")
    if multiple * bottom != top:
        common = gcd(num, den)
        trace.add(
            TraceRounding(
                reason=reason,
                exact=f"{num // common}/{den // common}",
                result=result,
                step=step,
                rounding=rounding,
            )
        )
    return result


def from_float_up(value: float, *, reason: str, trace: Trace) -> Decimal:
    """A float (the indicators of F3) as a decimal: its exact binary value, rounded up to 18."""
    return up18(Decimal.from_float(value), reason=reason, trace=trace)


def _scale(value: Decimal) -> int:
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int):
        raise ValueError("value must be finite")
    return -exponent if exponent < 0 else 0


def _scaled(value: Decimal, scale: int) -> int:
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("value must be finite")
    mantissa = int("".join(map(str, digits)))
    magnitude = mantissa * 10 ** (exponent + scale)
    return -magnitude if sign else magnitude
