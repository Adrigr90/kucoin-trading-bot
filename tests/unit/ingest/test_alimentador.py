"""What the recorder receives, as rows of the feed (02 §7.3.13, F5-E3c c2): the fixed cases of
rules R7 to R9. Every assertion names its rule, for the mutants.

- **R7, the rows of the messages:** a trade, a mark and a book in KuCoin's text; every
  message and control a proof; a book valid only when it passes §3.3 in its confirmed
  subscription, the same book again ignored; what makes no row, an anomaly with its proof.
- **R8, the disconnections:** once, when a connection that was up goes down, from its last
  proof since it came up; a stall, ``proceso_detenido`` of every connection up, up again at
  its end; a connection is a reconnection for the altas.
- **R9, the frontier and the clock:** both markets at ``now``; a clock that goes back stops
  the recorder, never a row dropped or placed where it was not received.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from kbot.ingest.alimentador import Alimentador, RelojAtrasado
from kbot.ingest.alimento import (
    Alimento,
    AlimentoError,
    Desconexion,
    Libro,
    Lote,
    Mark,
    Operacion,
    Prueba,
)
from tests.unit.ingest.alimento_comun import BTC, T0, UNIVERSO, XBT, alta, at
from tests.unit.ingest.messages import book, mark, trade
from tests.unit.sim.reglas import rechaza


def fed() -> Alimentador:
    f = Alimento(T0)
    f.universo(UNIVERSO)
    a = Alimentador(f)
    for market in ("SPOT", "FUTURES"):
        a.estado(market, "connected", at(0), "wss://", at(0))
    return a


def batch(a: Alimentador, s: float, *altas: tuple[str, str], rule: str) -> Lote:
    a.frontera(at(s))
    a.feed.interes([alta(i, key, s - 0.5) for i, key in enumerate(altas, 1)], [])
    lote = a.feed.lote()
    assert lote is not None, f"{rule} | no batch"
    a.feed.escrito(lote)
    return lote


# -- R7 ----------------------------------------------------------------------------------------


def test_r7_a_trade_a_mark_and_a_book_in_kucoins_text() -> None:
    a = fed()
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.2))
    a.mensaje("FUTURES", mark(XBT[1], at(0.1), mp="43818.9"), at(0.3))
    a.mensaje("SPOT", book("SPOT", BTC[1], 7, at(0.1)), at(0.4))
    a.control("FUTURES", at(0.5))
    lote = batch(a, 1, BTC, XBT, rule="R7")
    m = trade("SPOT", BTC[1], at(0.1))["d"]
    expected = Operacion(*BTC, str(m["M"]), "1", "100.1", "1", "buy", at(0.2))
    assert lote.operaciones == (expected,), f"R7 | {lote.operaciones}"
    ts = mark(XBT[1], at(0.1))["d"]["ts"]
    assert lote.marks == (Mark(XBT[1], str(ts), "43818.9", at(0.3)),), f"R7 | {lote.marks}"
    levels = ((("100.0", "2"), ("99.9", "1")), (("100.2", "1"), ("100.3", "3")))
    valid = Libro(*BTC, 5, at(0.4), True, 7, at(0.1), *levels)
    assert lote.libros == (valid,), f"R7 | {lote.libros}"
    proofs = (Prueba("SPOT", at(0.4)), Prueba("FUTURES", at(0.5)))
    assert lote.pruebas == proofs, f"R7 | the last proof of each second: {lote.pruebas}"
    assert a.anomalias == 0, f"R7 | anomalies {a.anomalias}"


def test_r7_a_book_is_valid_only_when_it_passes_its_checks_in_its_subscription() -> None:
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    batch(a, 1, BTC, rule="R7")  # BTC covered from here
    a.mensaje("SPOT", book("SPOT", BTC[1], 7, at(1.1)), at(1.11))
    a.mensaje("SPOT", book("SPOT", BTC[1], 7, at(1.1)), at(1.12))  # the same book again
    a.mensaje("SPOT", book("SPOT", BTC[1], 6, at(1.13)), at(1.14))  # its sequence went back
    crossed = book("SPOT", BTC[1], 8, at(1.15))
    crossed["d"]["b"] = [["101", "1"]]
    a.mensaje("SPOT", crossed, at(1.16))
    malformed = book("SPOT", BTC[1], 9, at(1.17))
    del malformed["P"]
    a.mensaje("SPOT", malformed, at(1.18))
    a.mensaje("SPOT", book("SPOT", BTC[1], 9, at(1.19), depth="50"), at(1.2))  # its own
    a.estado("SPOT", "disconnected", at(1.2), "ConnectionClosed: x", at(1.3))
    a.mensaje("SPOT", book("SPOT", BTC[1], 10, at(1.31)), at(1.32))  # not confirmed
    a.estado("SPOT", "connected", at(1.4), "wss://", at(1.4))
    a.mensaje("SPOT", book("SPOT", BTC[1], 3, at(1.41)), at(1.42))  # a new subscription
    lote = batch(a, 2, rule="R7")
    got = [(b.recibido, b.depth, b.valido, b.reason) for b in lote.libros]
    assert got == [  # the valid one of 1.11 gives way to the last valid of its second
        (at(1.14), 5, False, "sequence went back from 7 to 6"),
        (at(1.16), 5, False, "crossed book"),
        (at(1.18), 5, False, "malformed message"),
        (at(1.2), 50, True, None),
        (at(1.32), 5, False, "not subscribed"),
        (at(1.42), 5, True, None),
    ], f"R7 | {got}"


def test_r7_what_makes_no_row_is_an_anomaly_with_its_proof() -> None:
    a = fed()
    bad = trade("SPOT", BTC[1], at(0.1))
    bad["d"]["E"] = "1"  # a sequence that is not a whole number
    a.mensaje("SPOT", bad, at(0.2))
    a.mensaje("SPOT", {"T": "kline.SPOT", "d": {"s": BTC[1]}}, at(0.3))
    a.mensaje("SPOT", {"T": "trade.SPOT", "d": "nonsense"}, at(0.4))
    nul = trade("SPOT", BTC[1], at(0.1))
    nul["d"]["p"] = "1\x00"
    a.mensaje("SPOT", nul, at(0.5))
    lote = batch(a, 1, BTC, rule="R7")
    assert a.anomalias == 4, f"R7 | anomalies {a.anomalias}"
    assert lote.operaciones == (), f"R7 | {lote.operaciones}"
    assert lote.pruebas == (Prueba("SPOT", at(0.5)),), f"R7 | {lote.pruebas}"


def _bad(sequence: int, moment: float) -> dict[str, Any]:
    crossed = book("SPOT", BTC[1], sequence, at(moment))
    crossed["d"]["b"] = [["101", "1"]]
    return crossed


def test_r7_a_book_again_or_after_a_bad_one_as_the_depth_channel() -> None:
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    batch(a, 1, BTC, rule="R7")
    a.mensaje("SPOT", book("SPOT", BTC[1], 7, at(1.11)), at(1.11))
    a.mensaje("SPOT", _bad(9, 1.13), at(1.13))
    a.mensaje("SPOT", book("SPOT", BTC[1], 8, at(1.14)), at(1.14))  # after 7: a bad 9 is no step
    malformed = book("SPOT", BTC[1], 10, at(1.15))
    del malformed["P"]
    a.mensaje("SPOT", malformed, at(1.15))
    a.mensaje("SPOT", malformed, at(1.16))  # a malformed book has no sequence: again a row
    a.mensaje("SPOT", book("SPOT", BTC[1], 10, at(1.17)), at(1.17))  # its C, valid: taken
    a.mensaje("SPOT", book("SPOT", BTC[1], 11, at(2.11)), at(2.11))
    a.mensaje("SPOT", book("SPOT", BTC[1], 11, at(2.11)), at(2.12))  # the same book again
    lote = batch(a, 3, rule="R7")
    got = [(b.recibido, b.valido, b.reason) for b in lote.libros]
    assert got == [
        (at(1.13), False, "crossed book"),
        (at(1.15), False, "malformed message"),
        (at(1.16), False, "malformed message"),
        (at(1.17), True, None),
        (at(2.11), True, None),
    ], f"R7 | {got}"


def test_r7_a_book_the_base_cannot_hold_is_its_invalid_row() -> None:
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    batch(a, 1, BTC, rule="R7")
    a.mensaje("SPOT", book("SPOT", BTC[1], -1, at(1.1)), at(1.1))  # back, and not an int8
    a.mensaje("SPOT", book("SPOT", BTC[1], 2**63, at(1.2)), at(1.2))  # valid, not an int8
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(1.3), depth="50"), at(1.3))
    nul = book("SPOT", BTC[1], 2, at(1.4), depth="50")
    nul["d"]["a"] = [["100.2\x00", "1"]]  # valid, with a level the base cannot keep
    a.mensaje("SPOT", nul, at(1.4))
    lote = batch(a, 2, rule="R7")
    got = [(b.recibido, b.depth, b.valido, b.sequence, b.reason) for b in lote.libros]
    assert got == [
        (at(1.1), 5, False, None, "sequence went back from 1 to -1"),
        (at(1.2), 5, False, None, "unrepresentable book"),
        (at(1.3), 50, True, 1, None),
        (at(1.4), 50, False, 2, "a book level is not numeric"),
    ], f"R7 | {got}"
    assert a.anomalias == 0, f"R7 | anomalies {a.anomalias}"


def test_r7_rows_of_one_reading_of_the_clock_are_all_kept_in_their_order() -> None:
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    batch(a, 1, BTC, rule="R7")
    other = trade("SPOT", BTC[1], at(1.4))
    other["d"]["p"] = "100.2"  # another observation of the same trade
    try:
        a.mensaje("SPOT", _bad(7, 1.1), at(1.1))  # invalid, then valid: the same reading
        a.mensaje("SPOT", book("SPOT", BTC[1], 8, at(1.1)), at(1.1))
        a.mensaje("SPOT", book("SPOT", BTC[1], 9, at(1.2)), at(1.2))  # valid, then invalid
        a.mensaje("SPOT", _bad(10, 1.2), at(1.2))
        a.mensaje("SPOT", _bad(11, 1.3), at(1.3))  # two invalid
        a.mensaje("SPOT", _bad(12, 1.3), at(1.3))
        for message in (trade("SPOT", BTC[1], at(1.4)), other, trade("SPOT", BTC[1], at(1.4))):
            a.mensaje("SPOT", message, at(1.4))  # one sequence three times, one of them changed
        lote = batch(a, 2, rule="R7")
    except AlimentoError as exc:
        raise AssertionError(f"R7 | two rows of one reading stop the feed: {exc}") from exc
    got = [(b.recibido, b.orden, b.valido, b.sequence) for b in lote.libros]
    assert got == [
        (at(1.1), 0, False, 7),
        (at(1.2), 0, True, 9),  # the last valid one of its second, as §7.3.2
        (at(1.2), 1, False, 10),
        (at(1.3), 0, False, 11),
        (at(1.3), 1, False, 12),
    ], f"R7 | every invalid book of a reading is kept: {got}"
    trades = [(o.recibido, o.orden, o.price) for o in lote.operaciones]
    assert trades == [
        (at(1.4), 0, "100.1"),
        (at(1.4), 1, "100.2"),
        (at(1.4), 2, "100.1"),
    ], f"R7 | every observation of a trade is kept: {trades}"


def test_r7_r9_books_read_at_the_end_of_a_second_stay_in_it() -> None:
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    batch(a, 1, BTC, rule="R7")
    edge = at(1.999999)
    try:
        for sequence in (2, 3, 4):
            a.mensaje("SPOT", book("SPOT", BTC[1], sequence, edge), edge)
        lote = batch(a, 2, rule="R9")
    except AlimentoError as exc:
        raise AssertionError(f"R7 | rows of one reading of the clock: {exc}") from exc
    got = [(b.recibido, b.sequence) for b in lote.libros]
    assert got == [(edge, 4)], f"R9 | {got}"


def test_r9_any_reading_before_the_last_is_a_clock_that_went_back() -> None:
    for late in (
        lambda a: a.mensaje("SPOT", trade("SPOT", BTC[1], at(1.7)), at(1.7)),
        lambda a: a.control("FUTURES", at(1.7)),
        lambda a: a.estado("SPOT", "disconnected", at(1.0), "ConnectionClosed: x", at(1.7)),
    ):
        a = fed()
        a.frontera(at(1))
        a.mensaje("SPOT", trade("SPOT", BTC[1], at(1.8)), at(1.8))  # within the step
        with rechaza("R9", RelojAtrasado):
            late(a)
    # The step's reading is taken before the event loop gives what came meanwhile: a frontier
    # before the streams' last reading is no clock gone back; one before the last frontier is,
    # and so is a reading of the streams before the last frontier.
    a = fed()
    a.frontera(at(1))
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(1.8)), at(1.8))
    try:
        a.parada(at(1.0), at(1.7))  # so is the end of a stall, read by the step
        a.frontera(at(1.7))
    except RelojAtrasado as exc:
        raise AssertionError(f"R9 | a step reading before the last message: {exc}") from exc
    with rechaza("R9", RelojAtrasado):
        a.frontera(at(1.6))
    with rechaza("R9", RelojAtrasado):
        a.parada(at(1.0), at(1.6))
    a.frontera(at(2.0))
    with rechaza("R9", RelojAtrasado):
        a.control("SPOT", at(1.9))  # after the streams' last reading, before the frontier
    a = fed()
    a.mensaje("SPOT", book("SPOT", BTC[1], 1, at(0.5)), at(0.5))
    a.frontera(at(0.5))  # a row read at the frontier itself still enters its second
    try:
        a.mensaje("SPOT", book("SPOT", BTC[1], 2, at(0.5)), at(0.5))
        lote = batch(a, 1, BTC, rule="R9")
    except AlimentoError as exc:
        raise AssertionError(f"R9 | a row read at the frontier: {exc}") from exc
    got = [(b.sequence, b.orden) for b in lote.libros]
    assert got == [(2, 1)], f"R9 | {got}"


# -- R8 ----------------------------------------------------------------------------------------


def test_r8_a_disconnection_once_from_its_last_proof_since_it_came_up() -> None:
    a = fed()
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.2))
    a.estado("SPOT", "disconnected", at(0.2), "ConnectionClosed: x", at(0.6))
    a.estado("SPOT", "disconnected", at(0.7), "OSError: refused", at(0.8))  # still down
    a.estado("SPOT", "connected", at(0.9), "wss://", at(0.9))
    # the stream says its last proof was before it came up: not before it came up
    a.estado("SPOT", "disconnected", at(0.5), "no pong", at(0.95))
    lote = batch(a, 1, rule="R8")
    expected = (
        Desconexion("SPOT", at(0.2), at(0.6), "desconexion"),
        Desconexion("SPOT", at(0.9), at(0.95), "sin_pong"),
    )
    assert lote.desconexiones == expected, f"R8 | {lote.desconexiones}"


def test_r8_a_stall_is_a_stopped_process_of_every_connection_up() -> None:
    a = fed()
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.2))
    a.control("FUTURES", at(0.3))
    a.estado("FUTURES", "disconnected", at(0.3), "ConnectionClosed: x", at(0.4))
    a.parada(at(0.5), at(7))
    a.estado("SPOT", "disconnected", at(1), "ConnectionClosed: x", at(7.5))  # up at 7
    lote = batch(a, 8, rule="R8")
    expected = (
        Desconexion("FUTURES", at(0.3), at(0.4), "desconexion"),
        Desconexion("SPOT", at(0.2), at(7), "proceso_detenido"),
        Desconexion("SPOT", at(7), at(7.5), "desconexion"),
    )
    assert lote.desconexiones == expected, f"R8 | {lote.desconexiones}"


def test_r8_an_alta_never_opens_before_the_last_connection() -> None:
    a = fed()
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.2))
    a.estado("SPOT", "disconnected", at(0.2), "ConnectionClosed: x", at(0.3))
    a.estado("SPOT", "connected", at(0.6), "wss://", at(0.6))
    later = trade("SPOT", BTC[1], at(0.65))
    a.mensaje("SPOT", later, at(0.7))
    lote = batch(a, 1, BTC, rule="R8")
    opened = lote.cobertura[0]
    assert (opened.kind, opened.desde) == ("abierta", at(0.7)), f"R8 | {opened}"


# -- R9 ----------------------------------------------------------------------------------------


def test_r9_the_frontier_of_both_markets_and_a_clock_that_goes_back() -> None:
    a = fed()
    a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.9))
    a.frontera(at(1))  # Futures received nothing: its frontier is there too
    lote = a.feed.lote()
    assert lote is not None and lote.hasta == at(1), f"R9 | {lote}"
    with rechaza("R9", RelojAtrasado):
        a.mensaje("SPOT", trade("SPOT", BTC[1], at(0.1)), at(0.95))
    with rechaza("R9", RelojAtrasado):
        a.frontera(at(0.99))
    later = replace(lote, sha256=lote.sha256)
    assert a.feed.lote() is lote and later == lote, "R9 | the batch changed"
