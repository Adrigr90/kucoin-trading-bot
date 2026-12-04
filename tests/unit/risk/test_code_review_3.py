"""The third code review of F4-E2: F4E2-23 residual, the metadata version of each record."""

from __future__ import annotations

import pytest

from kbot.risk.exposure import total_risk
from kbot.risk.quantize import Trace, to_record
from kbot.risk.valuation import value_account
from tests.unit.risk.support import (
    LIMITS,
    futures_instrument,
    futures_position,
    params,
    snapshot,
    spot_instrument,
    spot_position,
)


def _records(version: str, atr: float | None):
    spot = spot_instrument(atr=atr)
    futures = futures_instrument(atr=atr)
    spot = spot.model_copy(
        update={"metadata": spot.metadata.model_copy(update={"version": version})}
    )
    futures = futures.model_copy(
        update={"metadata": futures.metadata.model_copy(update={"version": version})}
    )
    snap = snapshot(
        (spot, futures), spot_positions=(spot_position(),), futures_positions=(futures_position(),)
    )
    p = params()
    trace = Trace()
    valuation = value_account(snap, p, LIMITS, trace)
    risk = total_risk(snap, valuation, p, trace)
    return valuation, risk


@pytest.mark.parametrize("atr", [1.53125, None], ids=["completa", "incompleta"])
def test_equal_amounts_and_different_provenance(atr) -> None:
    v1, r1 = _records("v1", atr)
    v2, r2 = _records("v2", atr)
    assert [x.value for x in r1.positions] == [x.value for x in r2.positions]
    assert [x.closing_cost for x in v1.positions] == [x.closing_cost for x in v2.positions]
    assert {x.metadata_version for x in r1.positions} == {"v1"}
    assert {x.metadata_version for x in r2.positions} == {"v2"}
    assert {x.metadata_version for x in v2.positions} == {"v2"}
    assert to_record(r1) != to_record(r2)
    assert to_record(v1) != to_record(v2)
    assert (r1.quality == "completa") is (atr is not None)
