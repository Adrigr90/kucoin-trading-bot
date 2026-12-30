"""The lives of the base as KS2 and KS8 measure them (02 §7.12.4 and §7.12.5), in Kraken's base: the
broker books them, and the comparison reads them with its role and writes nothing. The accounts are
those of ``tests/unit/kraken/test_cuentas.py``; here, that each life is given to them as it was."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path

import psycopg
import pytest

from kbot.capa.contraste_plaza import Medida, medir, ns, vidas
from kbot.core.instancia import INSTANCE, KRAKEN
from kbot.kraken.cuentas import HORA, Juicio, Lectura, Tasa, suelo_hora
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_alimento import second
from tests.db.test_broker_db import MODELO, Mesa, Operativa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_broker_db import desk as desk
from tests.db.test_componentes_db import Due
from tests.db.test_resultados import call, check
from tools import contraste_kraken as herramienta

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(INSTANCE.name != KRAKEN, reason="only the simulated of Kraken has it"),
]
SECOND, MINUTE = timedelta(seconds=1), timedelta(minutes=1)
Connect = Callable[..., psycopg.Connection]


def rates(since: datetime, absolute: str = "0.36") -> dict[int, Tasa]:
    first = suelo_hora(ns(since))
    return {first + i * HORA: Tasa(first + i * HORA, D("0.0001"), D(absolute)) for i in range(4)}


def measured(connect: Connect, life: Operativa, tasas: dict[int, Tasa] | None = None) -> Medida:
    life.feed(**life.quiet)  # the batch after its last step
    with connect("kbot_broker") as conn:
        conn.execute("SET default_transaction_read_only = on")
        conn.commit()
        found = {one.reserva: one for one in vidas(conn, life.desk.paper)}
        check("KS2", life.reservation in found, f"it is not among them: {found}")
        given = rates(life.born) if tasas is None else tasas
        return medir(conn, life.desk.paper, found[life.reservation], MODELO, given)


def test_a_life_until_its_target_is_measured(desk: Mesa, connect: Connect) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.minutes()
    life.slots()
    life.feed("112", "110")
    check("KS2", life.step().liberada, "it is not released")
    found = measured(connect, life)
    said = call(
        desk.conn,
        "SELECT c.branch_res FROM trading.sim_classifications c JOIN trading.sim_results r"
        " USING (result_id) WHERE r.position_id = %s ORDER BY c.seq DESC LIMIT 1",
        life.position,
    )
    who = (found.vida, found.simbolo, found.res)
    check("KS2", who == (life.position, life.symbol, said), f"{who}, and the base says {said}")
    check("KS8", found.juicio is Juicio.ACREDITADA, f"{found.finales}")
    lots = desk.conn.execute(
        "SELECT l.kind, l.economic_at FROM trading.lots l"
        " JOIN trading.sim_orders o USING (order_id) WHERE o.position_id = %s"
        " OR o.intent_id = (SELECT intent_id FROM"
        " trading.risk_reservations WHERE reservation_id = %s) ORDER BY l.seq",
        (life.position, life.reservation),
    ).fetchall()
    check("KS2", (found.abierta, found.cerrada) == (lots[0][1], lots[-1][1]), f"{found}, {lots}")
    funding = found.financiacion
    assert funding is not None, f"KS2 | {found.falta}"
    held = F(ns(found.cerrada) - ns(found.abierta), HORA)
    coins = 3 * F(call(desk.conn, "SELECT multiplier * least(quantity_step, 1) FROM"
                       " market.instruments WHERE symbol = %s LIMIT 1", life.symbol))  # fmt: skip
    exact = sum(h.exacto for h in funding.horas)
    check("KS2", exact == F(36, 100) * coins * held, f"{exact}: {coins} coins for {held} hours")
    check("KS2", all(h.asentado == 0 for h in funding.horas), f"nothing was booked: {funding}")
    paid = call(
        desk.conn,
        "SELECT sum(abs(p.amount)) FROM ledger.postings p JOIN ledger.accounts a"
        " USING (ledger_account_id) JOIN trading.lot_events l USING (event_id)"
        " JOIN trading.sim_result_events e USING (event_id) JOIN trading.sim_results r"
        " USING (result_id) WHERE r.position_id = %s AND a.kind = 'fees'",
        life.position,
    )
    check("KS2", found.comisiones == paid > 0, f"its fees: {found.comisiones}, and {paid}")
    done = [(e.compra, e.bid, e.ask, e.niveles, e.lejos) for e in found.ejecuciones]
    entry = (True, D("99.9"), D("100"), ((D("100"), 3),), False)
    check("KS4", done == [entry], f"the target is a limit, and it is not one of them: {done}")


def test_every_life_of_the_account_is_in_the_census(desk: Mesa, connect: Connect) -> None:
    """Also the one that has no batch to be replayed with, or no position yet (F5K2-07)."""
    life = Operativa(desk)

    def seen() -> tuple[bool, bool, bool]:
        with connect("kbot_broker") as conn:
            found = {one.reserva: one for one in vidas(conn, desk.paper)}
        check("KS2", list(found) == [life.reservation], f"the lives of the account: {found}")
        one = found[life.reservation]
        check("KS2", (one.vida, one.simbolo) == (life.position, life.symbol), f"another: {one}")
        check("KS2", life.born <= one.consumida <= desk.now(), f"its entry: {one.consumida}")
        return one.corte is not None, one.cerrada is not None, one.soltada

    check("KS2", seen() == (False, False, False), "consumed, and with no step yet")
    life.enter()
    check("KS2", seen() == (False, False, False), "open, and without a batch after its step")
    life.feed(**life.quiet)
    check("KS2", seen() == (True, False, False), "open")
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.feed(**life.quiet)
    check("KS2", seen() == (True, True, False), "closed")


def test_an_entry_that_opened_nothing_is_no_life(desk: Mesa, connect: Connect) -> None:
    """While it is not released, it might be one; then it is known that it was not."""
    nothing = {"price": "100", "mark": "100"}
    life = Operativa(desk, first=nothing)
    life.feed(**nothing)
    life.until("the entry that takes nothing", **nothing)
    life.feed(**nothing)
    life.minutes()
    life.slots()
    for want in ([life.reservation], []):
        with connect("kbot_broker") as conn:
            found = [one.reserva for one in vidas(conn, desk.paper)]
        check("KS2", found == want, f"the lives of the account: {found}, and not {want}")
        life.step()
    check("KS2", life.released, "it was not released")


def test_an_open_life_is_looked_at_as_far_as_its_rates_go(desk: Mesa, connect: Connect) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("101", "101")
    life.step()
    life.minutes()
    found = measured(connect, life)
    check("KS8", (found.cerrada, found.res) == (None, None), f"{found}")
    check("KS2", (found.financiacion, found.falta) == (None, "sigue abierta"), f"{found}")
    check("KS8", found.juicio is Juicio.ACREDITADA, f"{found.finales}")
    check("KS8", found.abierta < found.visto <= desk.now(), f"{found.visto}")
    found = measured(connect, life, {})
    missing = "aún no hay con qué mirarla"
    check("KS8", {f.motivo for f in found.finales} == {missing}, f"{found.finales}")


def test_a_rate_that_is_not_that_of_the_base_measures_nothing(desk: Mesa, connect: Connect) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.minutes()
    given = rates(life.born)
    hour = suelo_hora(ns(life.born))
    with desk.conn.transaction():
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "INSERT INTO market.funding_rates (market, symbol, kind, funding_time, observed_at,"
            " rate, origen) VALUES ('FUTURES', %s, 'liquidado', %s, %s, 0.0002, 'historia')"
            " ON CONFLICT (market, symbol, kind, funding_time, observed_at)"
            " DO UPDATE SET rate = 0.0002",
            (life.symbol, *[datetime.fromtimestamp(hour / 10**9, UTC)] * 2),
        )
    found = measured(connect, life, given)
    why = "la tasa relativa de una hora no es la de la base"
    check("KS2", (found.financiacion, found.falta) == (None, why), f"{found}")
    check("KS8", {f.motivo for f in found.finales} == {why}, f"{found.finales}")


def test_the_tool_leaves_a_file_for_each_life(
    desk: Mesa, connect: Connect, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The one that is arguable makes it end with 1, once; the released one is final."""
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    life.feed(mark="199.2")
    life.until("the liquidation", mark="199.2")
    life.minutes()
    life.feed(**life.quiet)
    hour = suelo_hora(ns(life.born)) // 10**9
    text = json.dumps({"result": "success", "rates": [
        {"timestamp": f"{datetime.fromtimestamp(hour + 3600 * i, UTC):%Y-%m-%dT%H:%M:%SZ}",
         "fundingRate": 0, "relativeFundingRate": 0} for i in range(3)]})  # fmt: skip
    herramienta.guarda_tasas(tmp_path, life.symbol, text, desk.now())
    path = tmp_path / "vidas" / f"{life.reservation}.json"
    for ended in (1, 0):
        with connect("kbot_broker") as conn:
            conn.execute("SET default_transaction_read_only = on")
            conn.commit()
            given = herramienta.mide(tmp_path, conn, life.desk.paper, MODELO, desk.now())
        said = capsys.readouterr()
        check("KS8", given == ended, f"{given}: {said}")
        check("KS8", (f"DISCUTIBLE {life.position}" in said.out) == bool(ended), f"{said}")
        card = herramienta.de_json(path.read_text(encoding="utf-8"))
        check("KS8", card.juicio is Juicio.DISCUTIBLE, f"{card}")
        check("KS8", not card.definitiva, "nobody released it yet")
    text = "\n".join(herramienta.informe(herramienta.lee_censo(tmp_path), desk.now()))
    check("KS8", f"| {life.position} | {life.symbol} |" in text, text)


def test_a_life_without_its_rates_is_not_measured(desk: Mesa, connect: Connect) -> None:
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.minutes()
    found = measured(connect, life, {})
    missing = "falta la tasa absoluta de una hora"
    check("KS2", (found.financiacion, found.falta) == (None, missing), f"{found}")
    check("KS8", {f.motivo for f in found.finales} == {missing}, f"{found.finales}")
    check("KS8", found.juicio is Juicio.SIN_MEDIR, f"{found}")


def test_a_liquidation_is_that_of_every_reading_or_it_is_arguable(
    desk: Mesa, connect: Connect
) -> None:
    """The mark jumps from 100 to 200: all of them at once. At 199.2, not the maintenance over the
    entry price: the short still has 0.8, and it asks for 0.5."""
    for mark, judged in (("200", Juicio.ACREDITADA), ("199.2", Juicio.DISCUTIBLE)):
        life = Operativa(desk, direction=-1, stop="104.9")
        life.enter()
        life.feed(mark=mark)
        life.until("the liquidation", mark=mark)
        life.minutes()
        found = measured(connect, life, rates(life.born, "0"))
        check("KS8", found.juicio is judged, f"{mark}: {found.finales}")
        at = {f.instantes[Lectura.MARK_MONEDERO] for f in found.finales}
        check("KS8", at == {F(ns(found.cerrada))}, f"{mark}: {at}, closed at {found.cerrada}")


@pytest.mark.parametrize("candle", ["ninguna", "del exchange"])
def test_a_minute_that_nobody_vouches_for_has_the_range_of_its_candle(
    desk: Mesa, connect: Connect, candle: str
) -> None:
    """Its flow had a gap, and the candle of the exchange serves."""
    life = Operativa(desk)
    life.enter()
    life.feed("111", "110")
    life.until("the target", price="111", mark="110")
    life.minutes()
    with desk.conn.transaction():
        desk.conn.execute("SET LOCAL session_replication_role = replica")
        desk.conn.execute(
            "UPDATE market.data_quality_minute SET flow_state = 'S2' WHERE symbol = %s"
            " AND channel = 'mark-price'",
            (life.symbol,),
        )
        if candle == "ninguna":
            desk.conn.execute("DELETE FROM market.candles WHERE series = 'mark' AND symbol = %s",
                              (life.symbol,))  # fmt: skip
        else:
            desk.conn.execute(
                "UPDATE market.candles SET evidence = 'segundos_exchange', flow_state = NULL,"
                " flow_channel = NULL"
                " WHERE series = 'mark' AND symbol = %s",
                (life.symbol,),
            )
    found = measured(connect, life)
    want = Juicio.ACREDITADA if candle == "del exchange" else Juicio.SIN_MEDIR
    check("KS8", found.juicio is want, f"{candle}: {found.finales}")


def test_a_payment_out_of_the_hour_is_not_one_of_kraken(desk: Mesa, connect: Connect) -> None:
    """The real one of the tests cannot wait for the hour: the booking is read, and refused."""
    life = Operativa(desk)
    life.enter()
    due = second(desk.now()) + 2 * SECOND
    desk.announce(life.symbol, due, due - MINUTE)
    Due(desk, life.symbol, due)
    life.until("the funding", price="100", mark="100")
    life.until("the target", price="111", mark="110")
    life.minutes()
    found = measured(connect, life)
    check("KS2", found.falta == "un cobro fuera de su hora", f"{found}")
    check("KS8", found.juicio is Juicio.ACREDITADA, f"{found.finales}")


def test_a_stop_far_from_the_best_price_is_told(desk: Mesa, connect: Connect) -> None:
    """It takes a level at 1.1 % of the best bid: Kraken would have left it there."""
    life = Operativa(desk)
    life.enter()
    given = {
        "price": "94",
        "mark": "94",
        "book": ("94", "95"),
        "size": "1",
        "deep": [("92.9", "9")],
    }
    life.feed(**given)
    life.until("the stop", **given)
    life.minutes()
    found = measured(connect, life)
    stop = found.ejecuciones[-1]
    levels = ((D("94"), 1), (D("92.9"), 2))
    said = (stop.compra, stop.bid, stop.ask, stop.niveles, stop.lejos)
    check("KS4", said == (False, D("94"), D("95"), levels, True), f"{said}")


def test_a_corrected_result_has_no_funding_but_all_its_ends(desk: Mesa, connect: Connect) -> None:
    """A late mark that had liquidated the short before its stop."""
    life = Operativa(desk, direction=-1, stop="104.9")
    life.enter()
    before = life.feed(price="100", book=("99.9", "100"))
    life.feed("106", "106", ("105.9", "106"))
    life.until("the stop of a short", price="106", mark="106", book=("105.9", "106"))
    life.feed(mark="200", tau=before)
    life.step()
    life.minutes()
    found = measured(connect, life)
    check("KS2", found.falta == "su resultado está corregido", f"{found}")
    check("KS8", len(found.finales) > 1, f"{found.finales}")
    check("KS8", found.juicio is not Juicio.ACREDITADA, f"{found.finales}")
