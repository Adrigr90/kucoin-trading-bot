"""What the layer reads is what svc-risk may read (02 §7.5.11), without a database."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import kbot.capa
from tools.grant_policy import ALLOWED_GRANTS, RISK_READS

pytestmark = pytest.mark.regla("R10")

TABLE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE)\s+((?:config|ledger|market|ops|trading)\.\w+)(?!\()"
)


def test_every_table_the_layer_names_is_readable() -> None:
    named: set[str] = set()
    for file in Path(kbot.capa.__file__).parent.glob("*.py"):
        named |= set(TABLE.findall(file.read_text(encoding="utf-8")))
    assert {"trading.risk_reservations", "ledger.postings", "market.candles"} <= named
    readable = {
        grant.target
        for grant in ALLOWED_GRANTS
        if (grant.role, grant.privilege, grant.kind) == ("kbot_risk", "select", "table")
    }
    assert set(RISK_READS) <= readable
    assert named <= readable
