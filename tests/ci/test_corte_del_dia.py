"""The tests of the base do not cross the cut of the day (00:00 UTC): in the CI of 2 Jan 2027, one
that did was given ``e0_pendiente``, which its model does not know."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests.db.conftest import until_the_cut


@pytest.mark.parametrize(
    ("now", "waits"),
    [
        (datetime(2027, 1, 1, 12, 0, 0, tzinfo=UTC), 0.0),
        (datetime(2027, 1, 1, 23, 59, 29, 999_999, tzinfo=UTC), 0.0),
        (datetime(2027, 1, 1, 23, 59, 30, tzinfo=UTC), 30.1),
        (datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC), 1.1),
        (datetime(2027, 1, 2, 0, 0, 0, tzinfo=UTC), 0.0),
    ],
)
def test_it_waits_for_the_new_day_only_if_it_is_about_to_begin(now: datetime, waits: float) -> None:
    assert until_the_cut(now) == pytest.approx(waits)
