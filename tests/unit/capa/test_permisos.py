"""What the layer reads is what its services may read (02 §7.5.11), without a database."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

import pytest

import kbot.capa
from tools.grant_policy import ALLOWED_GRANTS

pytestmark = pytest.mark.regla("R10")

TABLE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE)\s+((?:config|ledger|market|ops|trading)\.\w+)(?!\()"
)
CAPA = Path(kbot.capa.__file__).parent
# What only svc-broker runs; both services follow the ledger.
BROKER = ("arranque", "broker", "caso", "cierre", "consumo", "repeticion")
BOTH = ("acreditados", "cuenta", "eventos", "libro")
NOBODY = ("recuento",)  # the statistics have no reader yet (§7.6.6)


def named(files: Iterable[Path]) -> set[str]:
    return {t for file in files for t in TABLE.findall(file.read_text(encoding="utf-8"))}


def readable(role: str) -> set[str]:
    return {
        grant.target
        for grant in ALLOWED_GRANTS
        if (grant.role, grant.privilege, grant.kind) == (role, "select", "table")
    }


def test_every_table_the_layer_names_is_readable() -> None:
    risk = named(f for f in CAPA.glob("*.py") if f.stem not in (*BROKER, *NOBODY))
    assert {"trading.risk_reservations", "ledger.postings", "market.candles"} <= risk
    assert risk <= readable("kbot_risk"), f"svc-risk: {risk - readable('kbot_risk')}"
    files = [CAPA / f"{name}.py" for name in (*BROKER, *BOTH)]
    broker = named(files)
    assert {"trading.sim_evidence", "market.feed_books", "ledger.events"} <= broker
    assert broker <= readable("kbot_broker"), f"svc-broker: {broker - readable('kbot_broker')}"
