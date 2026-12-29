"""The daily capture of Kraken's fees (02 §7.12.6): the same task as KuCoin's, whose clock and
faults are tested there, with the two answers of Kraken."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from kbot.capa.captura import KRAKEN_CONTRACTS, KRAKEN_FEES
from kbot.ingest.comisiones import HORA, MIRA, REINTENTO
from kbot.kraken.comisiones import ComisionesKraken
from kbot.kraken.grabador import GrabadorKraken
from kbot.kraken.rest import KrakenError, Respuesta

DUE = datetime(2026, 12, 30, tzinfo=UTC) + HORA
FEES = Path(__file__).parents[2] / "fixtures/kraken/feeschedules_2026-12-29.json"
SAID = {
    "feeschedules": FEES.read_text("utf-8"),
    "instruments": '{"result": "success", "instruments": [{"symbol": "PF_XBTUSD"}]}',
}


class Mundo:
    """Kraken, the database and the clock."""

    def __init__(self, now: datetime = DUE, broken: str = "") -> None:
        self.at, self.broken = now, broken
        self.asked: list[tuple[str, Any]] = []
        self.kept: list[dict[str, Any]] = []

    def now(self) -> datetime:
        return self.at

    async def pide(self, ruta: str, *, intentos: int | None = None) -> Respuesta:
        self.asked.append((ruta, intentos))
        self.at += timedelta(seconds=1)
        if ruta == self.broken:
            raise KrakenError(ruta, 503, "simulated")
        return Respuesta(ruta, f"https://x/{ruta}", {}, self.at, SAID[ruta])

    def ultima(self) -> datetime | None:
        return max((datetime.fromisoformat(k["received_at"]) for k in self.kept), default=None)

    def guardar(self, observacion: str) -> bool:
        self.kept.append(json.loads(observacion))
        return True

    def vuelta(self) -> timedelta:
        return asyncio.run(ComisionesKraken(self, self, self).vuelta())  # type: ignore[arg-type]


def test_it_keeps_the_two_answers_and_the_fee_of_each_contract() -> None:
    world = Mundo()
    assert world.vuelta() == MIRA
    (kept,) = world.kept
    assert kept["pairs"] == [{"market": "FUTURES", "symbol": "PF_XBTUSD", "identity": "0.0005"}]
    assert datetime.fromisoformat(kept["received_at"]) == DUE + timedelta(seconds=1)
    body = json.loads(kept["body"])
    assert body[KRAKEN_FEES] == SAID["feeschedules"]
    assert body[KRAKEN_CONTRACTS] == SAID["instruments"]
    assert world.asked == [("feeschedules", 1), ("instruments", 1)]  # each once
    assert world.vuelta() == MIRA and len(world.kept) == 1  # and one a day


@pytest.mark.parametrize("broken", ["feeschedules", "instruments"])
def test_without_one_of_them_there_is_none_and_it_is_tried_later(broken: str) -> None:
    world = Mundo(broken=broken)
    assert world.vuelta() == REINTENTO and world.kept == []


def test_before_its_hour_nothing_is_asked() -> None:
    world = Mundo(DUE - timedelta(minutes=1))
    world.kept = [{"received_at": (DUE - timedelta(days=1)).isoformat()}]
    assert world.vuelta() == MIRA and world.asked == []


def test_the_recorder_starts_it_only_with_where_to_keep_it() -> None:
    async def starts(registro: object) -> bool:
        world = Mundo()
        recorder = GrabadorKraken(None, rest=world, comisiones=registro)  # type: ignore[arg-type]
        stop = asyncio.Event()
        stop.set()
        task = recorder._start_fees(stop, world)  # type: ignore[arg-type]
        if task is not None:
            await task
        return task is not None

    assert asyncio.run(starts(Mundo()))
    assert not asyncio.run(starts(None))
