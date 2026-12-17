"""The evaluations of the bridge and their times (02 §7.4.2 and §7.4.4).

* **The nominal evaluations** ``E_n`` are on a grid of ``cadencia`` (15 s, at the seconds
  00, 15, 30 and 45), each with its cut ``c_n = E_n - margen`` (15 s).
* **An evaluation counts** only if it is made at ``rho_n`` with
  ``E_n <= rho_n <= E_n + tolerancia`` (5 s); otherwise it is lost.
* **Each decision instant X is judged once,** in ``E*(X)``: the first ``E_n`` with
  ``c_n >= X``. Its entry is admitted up to ``A(X) = E*(X) + admision`` (5 s).

The four values are provisional conventions [R], versioned with the bridge; F5-E6 measures
them. Pure: no clock is read here."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class CalendarioError(ValueError):
    """Times the calendar cannot use."""


@dataclass(frozen=True, slots=True)
class Calendario:
    cadencia: timedelta = timedelta(seconds=15)
    margen: timedelta = timedelta(seconds=15)  # M
    tolerancia: timedelta = timedelta(seconds=5)  # Delta_ev
    admision: timedelta = timedelta(seconds=5)  # Delta_adm

    def __post_init__(self) -> None:
        if self.cadencia <= timedelta(0) or timedelta(minutes=1) % self.cadencia:
            raise CalendarioError("the cadence divides a minute")
        if self.margen < timedelta(0) or self.tolerancia < timedelta(0):
            raise CalendarioError("the margin and the tolerance are not negative")
        if self.admision < timedelta(0):
            raise CalendarioError("the admission window is not negative")

    def es_nominal(self, e: datetime) -> bool:
        return (_utc(e) - _EPOCH) % self.cadencia == timedelta(0)

    def nominal_desde(self, t: datetime) -> datetime:
        """The first nominal evaluation at or after ``t``."""
        rest = (_utc(t) - _EPOCH) % self.cadencia
        return t if rest == timedelta(0) else t + (self.cadencia - rest)

    def corte(self, e: datetime) -> datetime:
        self._nominal(e)
        return e - self.margen

    def valida(self, e: datetime, rho: datetime) -> bool:
        """Whether the evaluation ``e`` made at ``rho`` counts."""
        self._nominal(e)
        return e <= _utc(rho) <= e + self.tolerancia

    def juicio(self, x: datetime) -> datetime:
        """E*(X): the first nominal evaluation whose cut is at or after ``x``."""
        return self.nominal_desde(_utc(x) + self.margen)

    def plazo(self, x: datetime) -> datetime:
        """A(X): the last instant at which an entry decided at ``x`` may be consumed."""
        return self.juicio(x) + self.admision

    def _nominal(self, e: datetime) -> None:
        if not self.es_nominal(e):
            raise CalendarioError(f"{e} is not a nominal evaluation")


def _utc(t: datetime) -> datetime:
    if t.tzinfo is None or t.utcoffset() != timedelta(0):
        raise CalendarioError(f"{t} is not an instant in UTC")
    return t


__all__ = ["Calendario", "CalendarioError"]
