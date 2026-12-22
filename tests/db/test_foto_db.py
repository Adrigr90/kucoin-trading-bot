"""The snapshot of the account against a prepared base (02 §7.5.9, F5-E5b): every field against
its source. The rule of these tests is R13 of §7.5.13."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import psycopg
import pytest

from kbot.capa.vidas import Vidas, leer
from kbot.risk.quantize import Trace
from kbot.risk.snapshot import RiskTier, RiskTierTable
from tests.db.test_asiento_db import CROSSING, Desk, as_dust, dust_of, future_symbol, spot_symbol
from tests.db.test_resultados import call, check
from tests.db.test_riesgo_db import canonical, locked

pytestmark = pytest.mark.db

TTL = timedelta(seconds=60)
TIERS = RiskTierTable(
    table_id="t-1",
    tiers=(
        RiskTier(level=1, min_risk_limit=D(0), max_risk_limit=D(1000), maintain_margin=D("0.005")),
    ),
)


@pytest.fixture
def desk(admin: psycopg.Connection) -> Desk:
    return Desk(admin)


def read(desk: Desk) -> tuple[Any, Vidas]:
    with locked(desk.conn, desk.paper) as at:
        return at, leer(desk.conn, desk.paper, at, TTL)


def same(what: str, found: Any, expected: Any) -> None:
    check("R13", found == expected, f"{what}: {found!r}, and not {expected!r}")


def test_a_new_account_has_only_its_cash(desk: Desk) -> None:
    _, found = read(desk)
    same("the lives", (found.spot, found.futures, found.dust, found.entradas), ((), (), (), ()))
    same(
        "the cash", (found.account.cash_free, found.account.deficit), (desk.balance("cash_free"), 0)
    )


def test_every_field_of_the_lives_comes_from_its_source(desk: Desk) -> None:
    future, spot = future_symbol(), spot_symbol()
    built, _, short = desk.entered(future, -1, risk_tiers=canonical(TIERS.model_dump(mode="json")))
    desk.settle(built)
    order = desk.closing(short, "2")
    desk.settle(desk.exit(order, short, 1, future))  # one executed, one pending
    held = desk.position(spot)
    crossing = desk.crossing(held)
    desk.send(CROSSING, crossing)
    consumed, consumed_reservation, _ = desk.consumed(future_symbol())
    prepared = desk.entry(future_symbol())
    desk.ready(prepared)
    desk.allowed(prepared)
    prepared_reservation, _ = desk.reservation(prepared)

    at, found = read(desk)
    same("the cash", found.account.cash_free, desk.balance("cash_free"))
    (position,) = found.futures
    same(
        "the short",
        (position.position_id, position.symbol, position.direction, position.family),
        (short, future, -1, "F1"),
    )
    same("its version", position.strategy_version, "F1@1")
    same("its contracts", (position.contracts, position.close_reserved), (2, 1))
    same("its notionals", (position.entry_notional, position.opening_value > 0), (D(200), True))
    same("its margin", position.margin, desk.balance(f"futures_margin:{short}"))
    same("its stop", (position.stop, position.stop_triggered_at), (D("104.9"), None))
    same("its tiers", position.risk_tiers, TIERS)
    (bought,) = found.spot
    same("the spot", (bought.position_id, bought.q, bought.close_reserved), (held, D(3), D(0)))
    cost = desk.balance(f"spot_cost:{spot[:-5]}:{held}")
    same("its cost", (bought.spot_cost, bought.stop), (cost, D("95.1")))
    seen = call(
        desk.conn,
        "SELECT triggered_at FROM trading.stop_crossings WHERE position_id = %s",
        held,
    )
    same("its crossing", bought.stop_triggered_at, seen)

    whole = found.reservas(at, TTL, {future: D("0.001")}, Trace())
    kinds = {r.reservation_id: r for r in whole}
    same("the reservations", len(whole), 3)
    expiry = call(
        desk.conn,
        "SELECT expires_at FROM trading.risk_reservations WHERE reservation_id = %s",
        prepared_reservation,
    )
    same("a prepared one", kinds[prepared_reservation].expires_at, expiry)
    waiting = kinds[consumed_reservation]
    same("a consumed one", (waiting.expires_at, waiting.symbol), (at + TTL, consumed["symbol"]))
    same(
        "its amounts", waiting.cash_reserved, desk.balance(f"cash_reserved:{consumed_reservation}")
    )
    (close,) = [r for r in whole if r.kind == "cierre"]
    same("the close", (close.symbol, close.direction, close.expires_at), (future, -1, at + TTL))
    same("its exposure", close.exposure, D("0.1049"))
    same(
        "the symbols",
        found.simbolos(),
        {
            ("FUTURES", future),
            ("SPOT", spot),
            ("FUTURES", consumed["symbol"]),
            ("FUTURES", prepared["symbol"]),
        },
    )


def test_what_ended_is_not_in_the_snapshot(desk: Desk) -> None:
    symbol = spot_symbol()
    position, lot = dust_of(desk, symbol)
    desk.settle(lot(as_dust(position, symbol)))
    _, found = read(desk)
    same("the closed ones", (found.spot, found.entradas, found.cierres), ((), (), ()))
    (dust,) = found.dust
    asset = symbol[:-5]
    same("the dust", (dust.asset, dust.symbol, dust.q_dust), (asset, symbol, D(3)))
    same("its cost", dust.dust_cost, desk.balance(f"dust_cost:{asset}"))
