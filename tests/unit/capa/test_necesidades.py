"""What the bridge keeps in memory of each instrument, and in which order it loads them
(``02`` §7.5.17): decided without the base."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

import pytest

from kbot.capa.puente import Memoria, _cubre, _necesidades
from kbot.puente.gestion import Vida
from kbot.puente.senales import EstadoPuente, Ocupacion, SenalLeida, Version
from kbot.puente.velas import EstadoMinuto, Velas
from kbot.strategies.recorded import CandleRow
from kbot.strategies.rules import Signal

pytestmark = pytest.mark.regla("R12")

MIN, DAY = timedelta(minutes=1), timedelta(days=1)
CORTE = datetime(2026, 12, 24, 0, 30, tzinfo=UTC)
TODAY = datetime(2026, 12, 24, tzinfo=UTC)
# 73 hours before the cut is the 20th at 23:30; with the 30 days before that day
OLDEST = datetime(2026, 11, 20, tzinfo=UTC)
YESTERDAY = TODAY - DAY


def leida(symbol: str, at: datetime, opened: datetime | None = None) -> SenalLeida:
    start = at - 5 * MIN if opened is None else opened
    senal = Signal(
        "f", "SPOT", symbol, "5m", start, 1, at, start, (), (None, None), (None, None), ()
    )
    return SenalLeida(f"{symbol}@{at}", senal, Version("f", "h", "c", "r"), at)


def vida(symbol: str, at: datetime) -> Vida:
    return Vida(f"p-{symbol}", leida(symbol, at), at)


def memoria(
    vidas: Iterable[Vida] = (), pendientes: Iterable[SenalLeida] = (), ocupan: Iterable[str] = ()
) -> Memoria:
    estado = replace(
        EstadoPuente(),
        pendientes=MappingProxyType({s.signal_id: s for s in pendientes}),
        ocupaciones=MappingProxyType(
            {("SPOT", s): (Ocupacion(f"entrada:{s}", CORTE),) for s in ocupan}
        ),
    )
    return Memoria(estado=estado, vidas=MappingProxyType({v.posicion: v for v in vidas}))


def test_what_each_instrument_needs_and_in_which_order() -> None:
    old = TODAY - 40 * DAY  # a life keeps the window of its signal, however old
    slow = TODAY - 3 * DAY  # a candle of a day, seen at its end
    found = _necesidades(
        memoria(
            [vida("VIDA", old + 5 * MIN)],
            [leida("ESPERA", TODAY - 2 * DAY, slow)],
            ["OCUPA", "VIDA"],
        ),
        [leida("NUEVA", CORTE - MIN), leida("ESPERA", CORTE - MIN)],
        CORTE,
        [("SPOT", "OTRO"), ("SPOT", "VIDA")],
    )
    got = {symbol: (n.orden, n.desde, n.minutos) for (_, symbol), n in found.items()}
    want = {
        "VIDA": (0, old - 30 * DAY, YESTERDAY),
        "ESPERA": (1, OLDEST, slow),
        "OCUPA": (2, OLDEST, YESTERDAY),
        "NUEVA": (3, OLDEST, YESTERDAY),
        "OTRO": (4, OLDEST, YESTERDAY),
    }
    assert got == want, f"R12 | {got}"


def test_two_signals_of_an_instrument_need_the_minutes_of_both() -> None:
    first, second = TODAY - 3 * DAY, TODAY - 2 * DAY
    for order in ([first, second], [second, first]):
        waiting = [leida("X", o + DAY, o) for o in order]
        need = _necesidades(memoria(pendientes=waiting), [], CORTE, [])["SPOT", "X"]
        assert need.minutos == first, f"R12 | {order}: {need}"


def test_without_a_state_only_what_is_asked_for_is_needed() -> None:
    found = _necesidades(Memoria(), [], CORTE, [("SPOT", "X")])
    assert list(found) == [("SPOT", "X")], f"R12 | {found}"


def test_a_memory_covers_what_it_has_read_from_its_first_day() -> None:
    def velas() -> Velas:
        return Velas("SPOT", "X", YESTERDAY, ("5m",))

    assert not _cubre(None, YESTERDAY, None), "R12 | nothing covers nothing"
    unread = velas()
    assert not _cubre(unread, YESTERDAY, None), "R12 | it has not been read"
    read = velas()
    states = [
        EstadoMinuto(YESTERDAY + k * MIN, "ausencia_no_verificable", YESTERDAY + (k + 1) * MIN)
        for k in range(1440)
    ]
    rows: list[CandleRow] = []
    read.leer(rows, states, CORTE)
    assert _cubre(read, YESTERDAY, YESTERDAY), "R12 | it has all of it"
    assert _cubre(read, TODAY, None), "R12 | it has more than what is needed"
    assert not _cubre(read, YESTERDAY - DAY, None), "R12 | it begins later"
    read.soltar(YESTERDAY, TODAY)  # its minutes let go, its bars kept
    assert _cubre(read, YESTERDAY, None), "R12 | its bars are enough for a life"
    assert not _cubre(read, YESTERDAY, YESTERDAY), "R12 | a signal needs its minutes"
