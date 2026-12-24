"""The corrective entry of a result: from the settled branch to a worse one (02 §7.2.8).

A correction exists only between two branches with the same complete residual state
(§7.2.6): then they differ only in the result accounts, ``cash_free`` and the deficit. Its
amounts are, for each result account, the difference of its signed balance in the ledger
between the new branch and the settled one, so they add up to ``-delta``, where
``delta = Res_new - Res_settled`` is computed against what is settled so far (earlier
corrections included) and is never positive, because what is retained never improves
(§7.2.7). The ledger takes ``-delta`` from ``cash_free`` up to what is free when it applies
it, and the rest goes to the deficit: the difference of the net resources, not of the cash
(F5E2-10). The request names the result, the revision it applies and its base revision.
The settled branch is what the ledger has of the position: its own entries (``asentada``) and
the corrections applied to it since (``previas``).

Each branch is the book of the position alone (the simulator keeps one per position), so the
balance of a result account in it is that of the position.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from kbot.ledger import accounts as acc
from kbot.ledger.events import Correccion
from kbot.risk.quantize import exact
from kbot.sim.posicion import Posicion, estado_residual

ZERO = Decimal(0)
CUENTAS = (acc.REALIZED_PNL, acc.FEES, acc.FUNDING, acc.LIQUIDATION_LOSS)


class CorreccionError(ValueError):
    """Two branches that a correction cannot join."""


def _solo(posicion: Posicion) -> None:
    others = set(posicion.book.res) - {posicion.id}
    if others:
        raise CorreccionError(f"a branch book with other positions: {sorted(others)}")


def corregible(asentada: Posicion, nueva: Posicion, vigentes: frozenset[str]) -> bool:
    """The two branches have the same complete residual state: a correction can join them.
    If not, there is no correction and the uncertainty is unbounded (§7.2.6)."""
    if asentada.id != nueva.id:
        raise CorreccionError("two branches of different positions")
    _solo(asentada)
    _solo(nueva)
    return estado_residual(asentada, vigentes) == estado_residual(nueva, vigentes)


def _importes(fix: Correccion) -> tuple[Decimal, ...]:
    return fix.realized_pnl, fix.fees, fix.funding, fix.liquidation_loss


@exact
def retenido(asentada: Posicion, previas: Sequence[Correccion] = ()) -> Decimal:
    """``Res`` of what is settled: that of its entries less what the corrections took."""
    return asentada.res - sum((v for fix in previas for v in _importes(fix)), ZERO)


@exact
def delta(asentada: Posicion, nueva: Posicion, previas: Sequence[Correccion] = ()) -> Decimal:
    """``Res_new - Res_settled``, against what is settled, corrections included (§7.2.8)."""
    return nueva.res - retenido(asentada, previas)


@exact
def correccion(
    asentada: Posicion,
    nueva: Posicion,
    vigentes: frozenset[str],
    resultado: str,
    revision: int,
    base: int,
    at: datetime,
    previas: Sequence[Correccion] = (),
) -> Correccion | None:
    """The ``correccion`` from the settled branch to ``nueva``; None if no result account
    changes. Two branches with another residual state, or a better new one, are refused."""
    if not corregible(asentada, nueva, vigentes):
        raise CorreccionError("another residual state: no correction, the uncertainty is unbounded")
    if base < 1 or revision <= base:
        raise CorreccionError("a correction applies a revision after its base")
    if delta(asentada, nueva, previas) > 0:
        raise CorreccionError("a correction never improves a result")
    hechos = [sum(vs, ZERO) for vs in zip(*(_importes(fix) for fix in previas), strict=True)]
    diffs = [
        nueva.book.balance(cuenta) - asentada.book.balance(cuenta) - hecho
        for cuenta, hecho in zip(CUENTAS, hechos or [ZERO] * len(CUENTAS), strict=True)
    ]
    if all(value == 0 for value in diffs):
        return None
    return Correccion(
        at, f"{resultado}:correccion:{revision}", nueva.id, resultado, revision, base, *diffs
    )


__all__ = ["CUENTAS", "CorreccionError", "correccion", "corregible", "delta", "retenido"]
