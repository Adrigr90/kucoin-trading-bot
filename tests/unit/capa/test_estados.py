"""The state of the minutes of a life (02 §7.5.18): what its candle, its terminal status and the
check of its operations say together, each only if it was known (F5E5B-05 and F5E5B-06). The
queries are answered here; ``tests/db/test_broker_db.py`` runs them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from kbot.capa import repeticion
from kbot.capa.alimento import DESCONEXIONES, Corte, Lectura
from kbot.capa.repeticion import COBERTURA, CONTRASTES, OPERACIONES, ULTIMOS, leer, series
from kbot.sim.marca import Canales
from kbot.sim.motor import Variante
from kbot.sim.ventanas import MinutoLast

pytestmark = pytest.mark.regla("R16")
D = Decimal
S = timedelta(seconds=1)
MINUTE = 60 * S
M = datetime(2026, 12, 25, 12, tzinfo=UTC)
NOW = M + 10 * MINUTE
SEEN = (D(95), D(111))  # the low and the high of the REST candle
MATCHES = ("compatible", "", *SEEN)


class Rows(Lectura):
    """The rows of each query, as the base would give them at the mark of its cut."""

    def __init__(self, hasta: datetime, given: dict[str, list[tuple[Any, ...]]]) -> None:
        super().__init__(None, Corte(7, hasta), ("SPOT", "BTC-USDT"))  # type: ignore[arg-type]
        self.found = given

    def rows(self, sql: str, **more: Any) -> list[tuple[Any, ...]]:
        return self.found.get(sql, [])


def states(
    monkeypatch: pytest.MonkeyPatch,
    *,
    check: tuple[Any, ...] | None = None,
    state: str = "cerrada_rest",
    ws: tuple[Decimal | None, Decimal | None] = (None, None),
    effective: tuple[str, str] | None = None,
    gap: tuple[datetime, datetime, datetime | None] | None = None,
    now: datetime = NOW,
) -> MinutoLast:
    asked: list[Any] = []

    def terminal(conn: Any, market: str, symbol: str, day: datetime, known: datetime) -> Any:
        asked.append(known)
        return {} if effective is None else {M: effective}

    monkeypatch.setattr(repeticion, "minute_statuses", terminal)
    rows: dict[str, list[tuple[Any, ...]]] = {
        ULTIMOS: [(M, state, *SEEN, *ws)],
        CONTRASTES: [] if check is None else [(M, *check)],
        DESCONEXIONES: [] if gap is None else [gap],
    }
    found = series(Rows(now, rows), M + 5 * S, 2 * S).last[M]
    assert set(asked) == {now}, f"the states are not of the mark of the batch: {asked}"
    return found


def test_a_checked_minute_is_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    found = states(monkeypatch, check=MATCHES)
    assert found == MinutoLast("cerrada_rest", None), f"{found}"


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (timedelta(0), "pendiente"),
        (timedelta(hours=49) - timedelta.resolution, "pendiente"),
        (timedelta(hours=49), "ausente"),
    ],
)
def test_one_without_its_check_is_not(
    monkeypatch: pytest.MonkeyPatch, after: timedelta, expected: str
) -> None:
    """Its absence is not ``compatible``: it waits while the recorder may still write it."""
    found = states(monkeypatch, now=M + after)
    assert (found.estado, found.contraste) == ("cerrada_rest", expected), f"{after}: {found}"


@pytest.mark.parametrize(
    "gap",
    [
        (M - 9 * S, M - 5 * S, M),  # it ends as the minute begins, and the minute is of the gap
        (M + 20 * S, M + 30 * S, M + 40 * S),
        (M + 61 * S, M + 70 * S, None),  # L before its last proof is of this minute
        (M - 5 * MINUTE, M - 4 * MINUTE, M + 5 * MINUTE),
    ],
)
def test_a_minute_of_a_gap_has_no_check(
    monkeypatch: pytest.MonkeyPatch, gap: tuple[datetime, datetime, datetime | None]
) -> None:
    """S29: its source is its candle, and the recorder writes no check of it."""
    found = states(monkeypatch, gap=gap)
    assert found.contraste is None, f"{gap}: {found}"


@pytest.mark.parametrize(
    "gap",
    [
        (M - 9 * S, M - 5 * S, M - S),
        (M + 62 * S, M + 70 * S, None),
        (M + 5 * MINUTE, M + 6 * MINUTE, M + 7 * MINUTE),
    ],
)
def test_a_minute_beside_a_gap_waits_for_its_check(
    monkeypatch: pytest.MonkeyPatch, gap: tuple[datetime, datetime, datetime | None]
) -> None:
    found = states(monkeypatch, gap=gap)
    assert found.contraste == "pendiente", f"{gap}: {found}"


def test_the_same_extremes_are_not_the_same_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    found = states(monkeypatch, check=("discrepa", "volumen", *SEEN))
    low, high = SEEN
    assert found == MinutoLast("discrepante", None, (low, low), (high, high)), f"{found}"


@pytest.mark.parametrize(
    ("check", "ws", "minimos", "maximos"),
    [
        (("discrepa", "minimo", D(97), D(111)), (None, None), (95, 97), (111, 111)),
        (("discrepa", "maximo", D(95), D(112)), (D(96), D(111)), (95, 96), (111, 112)),
        # the feed had none of its operations
        (("discrepa", "rest_sin_feed", None, None), (None, None), (95, 95), (111, 111)),
        (("discrepa", "volumen", *SEEN), (D(93), D(113)), (93, 95), (111, 113)),
    ],
)
def test_the_extremes_go_as_far_as_the_farthest_version(
    monkeypatch: pytest.MonkeyPatch,
    check: tuple[Any, ...],
    ws: tuple[Decimal | None, Decimal | None],
    minimos: tuple[int, int],
    maximos: tuple[int, int],
) -> None:
    found = states(monkeypatch, check=check, ws=ws)
    assert (found.estado, found.minimos, found.maximos) == ("discrepante", minimos, maximos), (
        f"{found}"
    )


def test_two_versions_of_an_operation_are_told_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    found = states(monkeypatch, check=("discrepa", "contradictoria,maximo", *SEEN))
    assert (found.estado, found.contraste) == ("discrepante", "contradictoria"), f"{found}"


@pytest.mark.parametrize(
    ("state", "effective"),
    [("discrepante", None), ("cerrada_cruzada", ("datos", "discrepante"))],
)
def test_a_discrepancy_of_the_candles_stands_with_a_compatible_check(
    monkeypatch: pytest.MonkeyPatch, state: str, effective: tuple[str, str] | None
) -> None:
    found = states(monkeypatch, check=MATCHES, state=state, effective=effective, ws=(D(94), D(111)))
    assert found.estado == "discrepante" and found.minimos == (94, 95), f"{found}"


def test_all_the_versions_of_an_operation_go_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    """F5E5B-09: the first one received is the operation, and the others keep it in doubt."""

    def nanos(at: datetime) -> str:
        return f"{int(at.timestamp())}000000000"

    rows = [
        (nanos(M + 5 * S), "100", "1", M + 6 * S),
        (nanos(M + 20 * S), "101", "2", M + 21 * S),
        (nanos(M + 5 * S), "100", "1", M + 22 * S),  # a copy
        (nanos(M + 70 * S), "101", "2", M + 71 * S),  # in another minute
        (nanos(M + 20 * S), "94", "2", M + 72 * S),
        (nanos(M + 30 * S), "100", "3", M + 73 * S),
        (nanos(M + 30 * S), "100.0", "3", M + 74 * S),  # the same price
    ]
    given = {COBERTURA: [(M, True)], OPERACIONES: rows}
    monkeypatch.setattr(repeticion, "Lectura", lambda conn, corte, par: Rows(corte.hasta, given))
    monkeypatch.setattr(Canales, "liberador", lambda self, L, V: lambda tau, known: known)
    found = leer(None, Corte(7, NOW), ("SPOT", "BTC-USDT"), 1, 2 * S, 20 * S).mercado  # type: ignore[arg-type]
    seen = [(o.secuencia, o.tau, o.precio) for o in found.operaciones]
    assert seen == [(1, M + 5 * S, D(100)), (2, M + 20 * S, D(101)), (3, M + 30 * S, D(100))], (
        f"one operation of each: {seen}"
    )
    assert found.variantes == (
        Variante(M + 20 * S, D(101), 2, M + 21 * S),
        Variante(M + 20 * S, D(94), 2, M + 72 * S),
        Variante(M + 70 * S, D(101), 2, M + 71 * S),
    ), f"{found.variantes}"
