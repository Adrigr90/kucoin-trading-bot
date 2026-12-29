"""What the base does by its exchange (02 §7.12.7, F5-K2a): the currency of its entries (KS5), the
parameters it takes (KS6) and the candle that executes a target (KS3). They run in KuCoin's base,
where nothing of it changes (KS1), and in Kraken's (``KBOT_TEST_BASE``)."""

from __future__ import annotations

import gzip
import itertools
import json
import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.core.instancia import INSTANCE, INSTANCES, KRAKEN, KUCOIN
from kbot.kraken import referencia
from kbot.ledger.accounts import MONEDA
from kbot.market.store import write_instruments, write_risk_tiers
from kbot.risk.snapshot import FuturesMetadata
from kbot.sim.ordenes import VelaLast, vela_atraviesa
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import Desk, future_symbol, stamp, untouched
from tests.db.test_asiento_db import desk as desk
from tests.db.test_asiento_reglas_db import minute, tried
from tests.db.test_mercado_db import market, only
from tests.db.test_resultados import accepted, call, check

pytestmark = pytest.mark.db

OTHER = next(i for i in INSTANCES.values() if i.name != INSTANCE.name)
MINUTE = timedelta(minutes=1)
IN_KRAKEN = INSTANCE.name == KRAKEN


def test_the_base_is_that_of_the_installation(admin: psycopg.Connection) -> None:
    said = call(admin, "SELECT name FROM market.exchange")
    check("KS1", said == INSTANCE.name, f"the tests are of {INSTANCE.name}, and the base of {said}")


# KS5 --------------------------------------------------------------------------------------

IN_CURRENCY: dict[str, tuple[str | None, str | None, str | None]] = {
    **dict.fromkeys(
        ("cash_free", "capital_inicial", "realized_pnl", "fees", "funding", "liquidation_loss",
         "deficit_simulado"),
        (None, None, None),
    ),
    "cash_reserved": (None, None, "o"),
    "futures_margin": (None, "p", None),
    "spot_cost": ("BTC", "p", None),
    "dust_cost": ("BTC", None, None),
}  # fmt: skip


def _key(kind: str, *parts: str | None) -> str:
    return ":".join((kind, *(p for p in parts if p is not None)))


@pytest.mark.parametrize("kind", IN_CURRENCY)
@pytest.mark.parametrize("unit", [INSTANCE.currency, OTHER.currency, "EUR"])
def test_an_account_is_in_the_currency_of_its_base(desk: Desk, kind: str, unit: str) -> None:
    asset, position, order = IN_CURRENCY[kind]
    # one of its own, that is not of the account of the desk: nothing of it was booked
    with desk.conn.transaction(force_rollback=True):
        desk.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        paper = desk.conn.execute(
            "INSERT INTO trading.paper_accounts (paper_account_id, name, capital) SELECT"
            " max(paper_account_id) + 1, %s, 1000 FROM trading.paper_accounts"
            " RETURNING paper_account_id",
            (uuid.uuid4().hex,),
        ).fetchone()
        assert paper is not None

        def write() -> None:
            with desk.conn.transaction():
                desk.conn.execute(
                    "INSERT INTO ledger.accounts (paper_account_id, key, kind, asset, position_id,"
                    " order_id, unit) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (paper[0], _key(kind, asset, position, order), kind, asset, position, order,
                     unit),
                )  # fmt: skip

        if unit == MONEDA:
            accepted("KS5", f"{kind} in {unit}", write)
        else:
            with pytest.raises(psycopg.Error) as refused:
                write()
            check("KS5", "KS5" in str(refused.value), f"{kind} in {unit}: {refused.value}")


def test_what_was_booked_is_in_it_and_the_assets_are_not_currencies(desk: Desk) -> None:
    desk.position()
    units = desk.conn.execute(
        "SELECT DISTINCT unit FROM ledger.postings WHERE paper_account_id = %s", (desk.paper,)
    ).fetchall()
    check("KS5", units == [(INSTANCE.currency,)], f"the units of the postings: {units}")


def test_the_base_lets_go_a_reservation_in_its_currency(desk: Desk) -> None:
    """The only entry that the base writes by itself."""
    entry = desk.entry(future_symbol())
    desk.ready(entry)
    desk.allowed(entry)
    held = call(
        desk.conn,
        "SELECT reservation_id FROM trading.risk_reservations WHERE paper_account_id = %s",
        desk.paper,
    )
    accepted(
        "KS5",
        "a reservation let go",
        lambda: call(
            desk.conn,
            "SELECT trading.release_reservation(%s, %s, 'caducada', 'prueba')",
            desk.paper,
            held,
        ),
    )
    units = desk.conn.execute(
        "SELECT DISTINCT unit FROM ledger.postings WHERE paper_account_id = %s"
        " AND event_id LIKE 'liberacion:%%'",
        (desk.paper,),
    ).fetchall()
    check("KS5", units == [(INSTANCE.currency,)], f"what was let go: {units}")


# KS6 --------------------------------------------------------------------------------------


@pytest.mark.parametrize("said", [None, KUCOIN, KRAKEN, "otra", ""])
def test_an_account_takes_only_the_parameters_of_its_exchange(desk: Desk, said: str | None) -> None:
    body = json.dumps({"version": "x"} | ({} if said is None else {"exchange": said}))

    def write() -> None:
        with desk.conn.transaction(force_rollback=True):
            # what a set is of comes before what it refers to: its other rules are not looked at
            desk.conn.execute(
                "INSERT INTO trading.parameter_sets SELECT (jsonb_populate_record("
                "NULL::trading.parameter_sets, to_jsonb(s) || %s::jsonb)).*"
                " FROM (SELECT * FROM trading.parameter_sets LIMIT 1) s",
                (json.dumps({"body": body, "version": "x", "seq": 9_999}),),
            )

    try:
        write()
        found = "taken"
    except psycopg.Error as error:
        found = "KS6" if "KS6" in str(error) else "another rule"
    foreign = (said if said is not None else KUCOIN) != INSTANCE.name
    check("KS6", (found == "KS6") is foreign, f"a set of {said!r} in {INSTANCE.name}: {found}")


# KS3 --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Minuto:
    """The truth of a minute: the close of the one before and its operations."""

    antes: D
    operaciones: tuple[D, ...]

    @property
    def ohlc(self) -> tuple[D, D, D, D]:
        """As each exchange makes its candle."""
        first = self.antes if IN_KRAKEN else self.operaciones[0]
        seen = (first, *self.operaciones)
        return first, max(seen), min(seen), self.operaciones[-1]


TARGET = {1: D(110), -1: D(90)}
STEPS = (D(-1), D(0), D(1))  # short of the target, at it and past it, in the sense of the profit
MINUTES = [
    (before, trades)
    for before in STEPS
    for n in (1, 2)
    for trades in itertools.product((D(-1), D(0), D(1), D(2)), repeat=n)
]


@pytest.mark.parametrize("direction", [1, -1])
def test_a_candle_executes_a_target_only_if_it_proves_an_operation_past_it(
    desk: Desk, direction: int
) -> None:
    """Every minute of one or two operations around the target. In Kraken, what the candle gives
    is never what nobody traded, and what it proves is not refused; the base and the engine say the
    same."""
    symbol = future_symbol()
    position = desk.position(symbol, direction)
    _, acts = desk.order(f"objetivo:{position}", "objetivo")
    start = minute(desk.now()) - 3 * MINUTE
    desk.back(position, acts - start + timedelta(seconds=10))
    price = desk.conn.execute(
        "SELECT limit_price FROM trading.sim_orders WHERE position_id = %s AND class = 'objetivo'",
        (position,),
    ).fetchone()
    assert price is not None
    for before, trades in MINUTES:
        told = Minuto(
            price[0] + direction * before, tuple(price[0] + direction * t for t in trades)
        )
        o, h, low, c = told.ohlc
        true = any(t > 0 for t in trades)
        with desk.conn.transaction(force_rollback=True):
            came = desk.candle(symbol, start, ohlc=tuple(map(str, (o, h, low, c))))
            built = desk.hit(
                position,
                f"vela:{stamp(start)}",
                economic=start + MINUTE / 2,
                released=max(came, start + MINUTE),
            )[0]
            try:
                tried(desk, built)
                taken = True
            except psycopg.Error as error:
                check("KS3", "KS3" in str(error), f"{told}: refused by another rule, {error}")
                taken = False
        engine = vela_atraviesa(direction, price[0], _vela(start, o, h, low, c))
        if IN_KRAKEN:
            check("KS3", not taken or true, f"{told}: executed, and nobody traded past it")
            check("KS3", taken == engine, f"{told}: the base says {taken}, the engine {engine}")
            proved = true and max(trades) > before
            check("KS3", taken or not proved, f"{told}: it proves an operation, and is refused")
        else:
            check("KS1", taken, f"{told}: KuCoin's base looks at the candle by itself")


def _vela(start: Any, o: D, h: D, low: D, c: D) -> VelaLast:
    changes: dict[str, Any] = {"apertura": o} if IN_KRAKEN else {}
    end = start + MINUTE
    return VelaLast(minuto=start, alto=h, bajo=low, disponible_en=end, t_lib=end, **changes)


@pytest.mark.skipif(not IN_KRAKEN, reason="KuCoin's base does not look at it")
def test_without_the_candle_by_then_nothing_is_executed(desk: Desk) -> None:
    symbol = future_symbol()
    position = desk.position(symbol)
    _, acts = desk.order(f"objetivo:{position}", "objetivo")
    start = minute(desk.now()) - 3 * MINUTE
    desk.back(position, acts - start + timedelta(seconds=10))
    trigger, half = f"vela:{stamp(start)}", start + MINUTE / 2
    never = desk.hit(position, trigger, economic=half, released=start + MINUTE)[0]
    untouched(desk, "KS3", "a candle that is not there", lambda: tried(desk, never), "KS3")
    desk.candle(future_symbol(), start, ohlc=("100", "111", "99", "100"))
    untouched(desk, "KS3", "that of another contract", lambda: tried(desk, never), "KS3")
    came = desk.candle(symbol, start, ohlc=("100", "111", "99", "100"))
    early = desk.hit(position, trigger, economic=half, released=came - timedelta(microseconds=1))[0]
    untouched(desk, "KS3", "one recorded later", lambda: tried(desk, early), "KS3")
    good = desk.hit(position, trigger, economic=half, released=came)[0]
    accepted("KS3", "the recorded one", lambda: tried(desk, good))


# KS1 and §7.12.4: what the risk service sees of a contract ----------------------------------

REST = Path(__file__).parents[1] / "fixtures" / "kraken" / "rest_2026-12-27.json.gz"


@pytest.mark.skipif(not IN_KRAKEN, reason="contracts of Kraken")
def test_every_eligible_contract_of_kraken_is_seen_in_whole_contracts(
    admin: psycopg.Connection,
) -> None:
    """From the real answer of 27 December, through what the recorder writes of it. The truth is
    taken here from the answer, without the code of the recorder."""
    with gzip.open(REST, "rt", encoding="utf-8") as file:
        answer = json.load(file, parse_float=str, parse_int=str)["instruments"]["instruments"]
    contracts = {
        symbol: row
        for symbol, row in referencia.perpetuos(answer).items()
        if referencia.elegible(row) and referencia.tramos(symbol, row)
    }
    check("KS1", len(contracts) > 10, f"only {len(contracts)} contracts")
    before = call(admin, "SELECT clock_timestamp()")
    with admin.transaction(force_rollback=True):
        rows = [referencia.instrumento(symbol, row) for symbol, row in contracts.items()]
        write_instruments(admin, [row for row in rows if row is not None], before)
        for symbol, row in contracts.items():
            write_risk_tiers(admin, symbol, referencia.tramos(symbol, row) or [], before)
        at = call(admin, "SELECT clock_timestamp()")
        for symbol, row in contracts.items():
            _seen(symbol, row, only(market(admin, at, [("FUTURES", symbol)])).metadata)


def _seen(symbol: str, row: dict[str, Any], seen: Any) -> None:
    step = D(10) ** -int(row["contractValueTradePrecision"])
    assert isinstance(seen, FuturesMetadata), symbol
    # one contract is one step, or one coin if the step is of several
    size = seen.multiplier
    check("KS1", size == min(step, D(1)), f"{symbol}: a contract of {size}, with a step of {step}")
    check("KS1", seen.lot_size * size == step, f"{symbol}: a lot of {seen.lot_size}")
    most = D(row["maxPositionSize"])
    held = seen.max_order_qty * size
    check("KS1", most - size < held <= most, f"{symbol}: at most {held}, and Kraken {most}")
    cap = D(row["maxRelativeFundingRate"])
    found = (seen.funding_rate_cap, seen.funding_rate_floor)
    check("KS1", found == (cap, -cap), f"{symbol}: the funding between {found}, and not {cap}")
    levels = row["marginSchedules"]["europa"]["retail"]
    assert seen.risk_tiers is not None, symbol
    tiers = seen.risk_tiers.tiers
    check(
        "KS1",
        [(t.min_risk_limit, t.maintain_margin) for t in tiers]
        == [(D(v["numNonContractUnits"]), D(v["maintenanceMargin"])) for v in levels],
        f"{symbol}: its tiers, {tiers}",
    )
    check("KS1", tiers[-1].max_risk_limit == D(10) ** 12, f"{symbol}: the last tier, {tiers[-1]}")
