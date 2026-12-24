"""The invariant of the lives that the snapshot computes by itself (02 §7.5.6 and §7.5.9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from kbot.capa.foto import repetidas
from kbot.risk.snapshot import Reservation

pytestmark = pytest.mark.regla("R13")

AT = datetime(2026, 12, 20, 10, tzinfo=UTC)
MICRO = timedelta(microseconds=1)


def entry(ident: str, symbol: str, expires_at: datetime) -> Reservation:
    return Reservation(
        reservation_id=ident,
        kind="entrada",
        family="F1",
        strategy_version="F1@1",
        symbol=symbol,
        direction=1,
        exposure=D(100),
        planned_risk=D(5),
        cash_reserved=D(101),
        expires_at=expires_at,
    )


def test_two_live_entries_in_an_instrument() -> None:
    later = AT + MICRO
    a, b, c = entry("a", "X", later), entry("b", "X", later), entry("c", "Y", later)
    assert repetidas((a, c), AT) == ()
    assert repetidas((a, b, c), AT) == ("exclusion:X",)
    assert repetidas((a, entry("b", "X", AT), c), AT) == ()  # one that expires at the instant
    assert repetidas((), AT) == ()
