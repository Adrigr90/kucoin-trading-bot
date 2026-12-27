"""What a tool shows of a life whose lines go on with another margin (02 §7.6.6; F5E5C-03), from its
events to ``trading.life_steps``. On its own, because it waits for two whole minutes: the mutants of
the resolution run ``test_resolucion_db`` once each."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from kbot.capa.cierre import finales
from tests.db.test_alimento import after
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import SECOND
from tests.db.test_asiento_reglas_db import MINUTE
from tests.db.test_broker_db import Mesa
from tests.db.test_broker_db import conectados as conectados
from tests.db.test_index_5_db import FIRST, LAST, index, next_minute, quiet
from tests.db.test_intenciones_db import Connect
from tests.db.test_resolucion_db import Supuesta
from tests.db.test_resolucion_db import desk as desk
from tests.db.test_resultados import check

pytestmark = pytest.mark.db


def test_two_that_go_on_with_another_margin_are_two(desk: Mesa, connect: Connect) -> None:
    """F5E5C-03: a funding on each side of a partial exit, both supposed, whose true marks give the
    same result and leave another margin in the contract that is still open."""
    life = Supuesta(desk, early=True)
    first = next_minute(desk, 2)
    second = first + MINUTE

    def comes(at: datetime, ends: tuple[str, str]) -> None:
        desk.announce(life.symbol, at, at - MINUTE)
        life.comes(at)
        life.settled.write_rate()
        index(desk.conn, life.symbol, at, ends)

    index(desk.conn, life.symbol, first - MINUTE, FIRST)
    comes(first, LAST)
    quiet(first - 4 * SECOND, life)
    life.until("the first funding", **life.quiet)
    exit_ = {"price": "95", "mark": "100", "book": ("95", "95.2"), "size": "1"}
    life.until("2 of its 3 contracts", groups=2, **exit_)
    comes(second, FIRST)
    while desk.now() < second:  # without a book, what is left of the exit waits
        life.feed(mark="100")
        after(desk.now() + 2 * SECOND)
    life.until("the second funding", mark="100")
    supposed = [(how, mark) for how, mark, _ in life.booked()]
    check("R19", supposed == [("index_5", Decimal("106.05"))] * 2, f"what is booked: {supposed}")
    # What is booked paid with 3 contracts and then with 1. The line without a supposed mark waits
    # for the first true one, and then it knows both fundings and the exit at once: in the worst
    # order, the 3 contracts pay both. 4 x 106.05 is 3 x (70.7 + 70.7), with another margin left.
    life.feed(mark="70.7", tau=first)
    life.feed(mark="70.7", tau=second)
    paso = life.after_a_batch(mark="100").paso
    assert paso is not None
    money = {paso.linea.posicion.res, *(w.linea.posicion.res for w in paso.mundos.todos)}
    check("R19", len(money) == 1, f"the two do not have the same result: {money}")
    check("R19", finales(paso) == (None, 2), f"with another margin in it: {finales(paso)}")
    check("R19", life.ends() == (None, 2), f"what a tool shows: {life.ends()}")
    with connect("kbot_broker") as again:  # another process, that simulates it from the start
        desk.broker = again
        paso = life.after_a_batch(mark="100").paso
        assert paso is not None
        said_ = finales(paso), life.ends()
    check("R19", said_ == ((None, 2), (None, 2)), f"from the start: {said_}")
