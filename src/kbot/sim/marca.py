"""The progress of each channel, the ordering mark W and the release of an observation
(02 §7.2.3).

* An event channel (trades, books) advances by time: ``min(t, p + V) - L``, with ``p`` the
  ``disponible_en`` of its last proof of life at ``t``. It is ``t - L`` while that proof is at
  most V old, and freezes at ``p + V - L`` when the channel goes quiet, so it never goes back.
  Without any proof it has no progress.
* A periodic channel (the mark) advances with each value, to the greatest τ received by ``t``,
  and freezes when it goes quiet.
* ``W(t)`` is the least progress of the channels the live positions and orders need; one of
  them without progress leaves no mark, and nothing is released.
* An observation is released at the first instant ``t`` with ``W(t) >= τ`` and
  ``disponible_en <= t``: its ``t_lib``. W only changes at an arrival (a proof, a value) or
  when an event channel catches up with τ (``t = τ + L``), so ``t_lib`` is the first of those
  instants, from ``disponible_en`` on, that meets both conditions.
"""

from __future__ import annotations

import itertools
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


class MarcaError(ValueError):
    """Channels the mark cannot be computed from."""


def _sorted(values: Sequence[datetime], what: str) -> None:
    if any(b < a for a, b in itertools.pairwise(values)):
        raise MarcaError(f"{what} in the order of their disponible_en")


@dataclass(frozen=True, slots=True)
class CanalSucesos:
    """An event channel: the ``disponible_en`` of its proofs of life, in order."""

    nombre: str
    pruebas: tuple[datetime, ...]

    def __post_init__(self) -> None:
        _sorted(self.pruebas, "the proofs of a channel")

    def llegadas(self) -> tuple[datetime, ...]:
        return self.pruebas


@dataclass(frozen=True, slots=True)
class CanalPeriodico:
    """A periodic channel: each value as (τ, disponible_en), in the order of arrival."""

    nombre: str
    valores: tuple[tuple[datetime, datetime], ...]

    def __post_init__(self) -> None:
        _sorted([d for _, d in self.valores], "the values of a channel")

    def llegadas(self) -> tuple[datetime, ...]:
        return tuple(d for _, d in self.valores)


Canal = CanalSucesos | CanalPeriodico


def progreso(canal: Canal, t: datetime, L: timedelta, V: timedelta) -> datetime | None:
    """The progress of ``canal`` at ``t``, or None if it has none yet."""
    if isinstance(canal, CanalSucesos):
        n = bisect_right(canal.pruebas, t)
        if n == 0:
            return None
        return min(t, canal.pruebas[n - 1] + V) - L
    seen = [tau for tau, disponible in canal.valores if disponible <= t]
    return max(seen) if seen else None


def marca(canales: Sequence[Canal], t: datetime, L: timedelta, V: timedelta) -> datetime | None:
    """``W(t)``: the least progress of the channels needed; None if one has none."""
    if not canales:
        raise MarcaError("a mark needs the channels of the live positions and orders")
    values = [progreso(canal, t, L, V) for canal in canales]
    if any(v is None for v in values):
        return None
    return min(v for v in values if v is not None)


def t_lib(
    tau: datetime,
    disponible_en: datetime,
    canales: Sequence[Canal],
    L: timedelta,
    V: timedelta,
) -> datetime | None:
    """The release of an observation: the first instant from ``disponible_en`` with
    ``W >= τ``; None if the channels known so far never reach it."""
    candidates = {disponible_en, tau + L}
    for canal in canales:
        candidates.update(canal.llegadas())
    for t in sorted(c for c in candidates if c >= disponible_en):
        w = marca(canales, t, L, V)
        if w is not None and w >= tau:
            return t
    return None


__all__ = [
    "Canal",
    "CanalPeriodico",
    "CanalSucesos",
    "MarcaError",
    "marca",
    "progreso",
    "t_lib",
]
