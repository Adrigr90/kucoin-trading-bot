"""The check of a covered minute against its REST candle (02 §7.3.13, F5E3C2-02, 10 to 12).

R11, the cut: its two anchors, the candle's and the coverage's, and the higher one.
R12, the minutes §7.3.6 resolves as a gap with their candle, left out.
R13, the check: exact, by ``M`` and sequence as numbers, with every reason.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.ingest.alimento import Operacion
from kbot.ingest.contraste import (
    EXACTO,
    VENTANA,
    Cobertura,
    LoteEscrito,
    Vela,
    comprobar,
    contraste,
    corte,
    fuera,
)

M = datetime(2026, 12, 16, 22, 21, tzinfo=UTC)  # the minute checked
REST = M + timedelta(seconds=75)  # its REST candle is recorded 15 s after it ends


def at(s: float) -> datetime:
    return M + timedelta(seconds=s)


def ns(s: float) -> int:
    delta = at(s) - datetime(1970, 1, 1, tzinfo=UTC)  # exact, in whole microseconds
    return (delta.days * 86_400 + delta.seconds) * 10**9 + delta.microseconds * 1_000


def candle(o: str = "100", h: str = "102", lo: str = "99", c: str = "101", v: str = "4") -> Vela:
    """The candle of trades of sizes that add up to ``v``: UTA counts each one twice."""
    twice = EXACTO.multiply(2, D(v))
    return Vela("SPOT", "BTC-USDT", M, REST, D(o), D(h), D(lo), D(c), twice)


def lote(batch_id: int, s: float, lost: tuple[float, float] | None = None) -> LoteEscrito:
    span = (at(lost[0]), at(lost[1])) if lost else None
    return LoteEscrito(batch_id, at(s), f"{batch_id:064x}", span)


def abierta(batch_id: int, interest: int, desde: float) -> Cobertura:
    return Cobertura(batch_id, interest, "abierta", desde=at(desde))


def cerrada(batch_id: int, interest: int, hasta: float) -> Cobertura:
    return Cobertura(batch_id, interest, "cerrada", hasta=at(hasta))


def trade(
    s: float,
    sequence: int,
    price: str,
    size: str = "1",
    batch: int = 1,
    recibido: datetime | None = None,
    symbol: str = "BTC-USDT",
) -> tuple[int, Operacion]:
    """A trade of ``M`` = ``s``, received then unless ``recibido`` says otherwise."""
    row = Operacion(
        "SPOT", symbol, str(ns(s)), str(sequence), price, size, "buy", recibido or at(s)
    )
    return batch, row


BATCHES = [lote(1, 30), lote(2, 74), lote(3, 75), lote(4, 75), lote(5, 81)]


# -- R11 -----------------------------------------------------------------------------------------


def test_r11_the_cut_is_the_first_batch_after_the_candle_and_with_the_coverage() -> None:
    cut = corte(candle(), BATCHES, [abierta(1, 7, -10)])
    assert cut is not None, "R11 | a covered minute with its candle has its cut"
    # 3 and 4 have the same mark: the lowest one
    assert (cut.corte_vela, cut.corte_cobertura, cut.lote) == (3, 1, 3), f"R11 | {cut}"
    assert cut.sha256 == f"{3:064x}", "R11 | the hash of another batch"
    assert corte(candle(), BATCHES[:2], [abierta(1, 7, -10)]) is None, "R11 | no batch after REST"


def test_r11_an_alta_after_the_candle_brings_the_cut_to_its_batch() -> None:
    """The ring of an alta written after the candle: the cut reaches its batch (F5E3C2-10)."""
    cut = corte(candle(), BATCHES, [abierta(5, 7, 0)])
    assert cut is not None and (cut.corte_vela, cut.corte_cobertura) == (3, 5), f"R11 | {cut}"
    assert cut.lote == 5 and cut.sha256 == f"{5:064x}", f"R11 | {cut}"


def test_r11_the_first_coverage_of_the_minute_and_none_from_after_it() -> None:
    both = [abierta(2, 7, -5), abierta(5, 8, -60)]  # a later alta does not move the cut
    cut = corte(candle(), BATCHES, both)
    assert cut is not None and cut.corte_cobertura == 2, f"R11 | {cut}"
    assert corte(candle(), BATCHES, [abierta(1, 7, 0.5)]) is None, "R11 | covered from after it"
    assert corte(candle(), BATCHES, []) is None, "R11 | not covered"


def test_r11_a_close_inside_the_minute_leaves_it_out_and_one_at_its_end_does_not() -> None:
    inside = [abierta(1, 7, -10), cerrada(2, 7, 59)]
    assert corte(candle(), BATCHES, inside) is None, "R11 | closed inside the minute"
    at_end = [abierta(1, 7, -10), cerrada(2, 7, 60)]
    cut = corte(candle(), BATCHES, at_end)
    assert cut is not None and cut.corte_cobertura == 1, f"R11 | closed at its end: {cut}"
    other = [abierta(1, 7, -10), cerrada(2, 7, 30), abierta(1, 8, -5)]
    cut = corte(candle(), BATCHES, other)
    assert cut is not None and cut.corte_cobertura == 1, f"R11 | another alta covers it: {cut}"


# -- R12 -----------------------------------------------------------------------------------------


def test_r12_a_disconnection_leaves_out_its_minutes_from_a_minus_l_to_r() -> None:
    assert fuera(M, [], [(at(61), at(130), 2)], 3), "R12 | the minute of a - L"
    assert not fuera(M, [], [(at(62), at(130), 2)], 3), "R12 | a - L in the next minute"
    assert fuera(M, [], [(at(-200), at(0), 2)], 3), "R12 | the minute of r"
    assert not fuera(M, [], [(at(-200), at(-1), 2)], 3), "R12 | r in the minute before"
    assert not fuera(M, [], [(at(10), at(20), 4)], 3), "R12 | a disconnection after the cut"


def test_r12_an_interval_lost_by_the_chain_leaves_out_its_minutes() -> None:
    assert fuera(M, [lote(2, 74, lost=(-300, 30))], [], 3), "R12 | a lost interval"
    assert not fuera(M, [lote(4, 75, lost=(-300, 30))], [], 3), "R12 | lost after the cut"
    assert not fuera(M, [lote(2, 74, lost=(-300, -61))], [], 3), "R12 | lost before"


# -- R13 -----------------------------------------------------------------------------------------


TRADES = [trade(1, 1, "100"), trade(20, 2, "102"), trade(30, 3, "99"), trade(59.9, 4, "101")]


def test_r13_the_same_trades_as_the_candle_are_compatible() -> None:
    result = contraste(candle(), TRADES, 3)
    assert result.resultado == "compatible" and result.motivos == (), f"R13 | {result}"
    assert (result.operaciones, result.volume) == (4, D(4)), f"R13 | {result}"
    exact = contraste(candle(o="100.00", v="4.0"), TRADES, 3)
    assert exact.resultado == "compatible", f"R13 | the same numbers: {exact}"


def test_r13_the_candle_counts_the_two_sides_of_each_trade() -> None:
    """As KuCoin gave it on 25 Dec 2026: 8 contracts in the candle for the 4 of its trades."""
    vela = Vela("SPOT", "BTC-USDT", M, REST, D(100), D(102), D(99), D(101), D(8))
    result = contraste(vela, TRADES, 3)
    assert result.motivos == () and result.volume == D(4), f"R13 | the two sides: {result}"
    once = contraste(replace(vela, volume=D(4)), TRADES, 3)
    assert once.motivos == ("volumen",), f"R13 | half of its trades: {once}"


def test_r13_no_trade_against_a_candle_with_volume_and_without() -> None:
    dead = contraste(candle(), [], 3)
    assert dead.motivos == ("rest_sin_feed",), f"R13 | {dead}"
    assert dead.resultado == "discrepa", f"R13 | {dead}"
    quiet = contraste(candle(v="0"), [], 3)
    assert quiet.resultado == "compatible", f"R13 | nothing on either side: {quiet}"
    extra = contraste(candle(v="0"), TRADES, 3)
    assert "feed_sin_rest" in extra.motivos, f"R13 | {extra}"


def test_r13_a_trade_missing_says_every_aggregate_it_changes() -> None:
    result = contraste(candle(), [TRADES[0], TRADES[2], TRADES[3]], 3)
    assert result.motivos == ("maximo", "volumen"), f"R13 | {result}"
    result = contraste(candle(), TRADES[1:], 3)
    assert result.motivos == ("apertura", "volumen"), f"R13 | {result}"
    result = contraste(candle(v="8"), TRADES, 3)
    assert result.motivos == ("volumen",), f"R13 | the volume alone: {result}"


def test_r13_by_m_and_sequence_as_numbers_and_only_the_minute_up_to_the_cut() -> None:
    same_m = [trade(1, 10, "105"), trade(1, 9, "100"), *TRADES[1:]]  # 9 before 10
    result = contraste(candle(h="105", v="5"), same_m, 3)
    assert result.open == D("100") and result.motivos == (), f"R13 | {result}"
    by_m = [trade(5, 11, "100"), trade(1, 12, "101.5"), *TRADES[1:]]  # M before sequence
    result = contraste(candle(o="101.5", v="5"), by_m, 3)
    assert result.motivos == (), f"R13 | {result}"
    outside = [*TRADES, trade(-0.001, 0, "90"), trade(60, 5, "110"), trade(10, 6, "120", batch=4)]
    result = contraste(candle(), outside, 3)
    assert result.motivos == () and result.operaciones == 4, f"R13 | {result}"


def test_r13_copies_of_a_sequence_are_one_trade_in_either_order() -> None:
    """F5E3C2-15: the same trade on the other connection of a rotation counts once."""
    for again in (
        trade(20, 2, "102", recibido=at(21)),  # after it
        trade(20, 2, "102.0", recibido=at(19)),  # before it, the same number
    ):
        for rows in ([*TRADES, again], [again, *TRADES]):
            result = contraste(candle(), rows, 3)
            assert result.motivos == () and result.operaciones == 4, f"R13 | twice: {result}"
            assert result.volume == D("4"), f"R13 | the volume counted twice: {result}"


def test_r13_versions_of_a_sequence_that_differ_are_contradictory() -> None:
    """F5E3C2-15: another price, size, M or side of the same sequence is a contradiction,
    in either order and also when the first received agrees with the candle."""
    versions = {
        "price": trade(20, 2, "110", recibido=at(21)),
        "size": trade(20, 2, "102", size="2", recibido=at(21)),
        "M in the minute": trade(25, 2, "102", recibido=at(21)),
        "M in another minute": trade(80, 2, "102", recibido=at(21)),
    }
    side = Operacion("SPOT", "BTC-USDT", str(ns(20)), "2", "102", "1", "sell", at(21))
    versions["side"] = (1, side)
    for what, other in versions.items():
        for rows in ([*TRADES, other], [other, *TRADES]):
            result = contraste(candle(), rows, 3)
            assert result.motivos == ("contradictoria",), f"R13 | {what}: {result}"
            assert result.operaciones == 4, f"R13 | {what}: the first received counts: {result}"
    first = trade(20, 2, "110", recibido=at(19))  # received first: its aggregates, not the truth
    result = contraste(candle(), [first, *TRADES], 3)
    assert result.motivos == ("contradictoria", "maximo"), f"R13 | {result}"
    later = trade(20, 2, "110", batch=4, recibido=at(21))  # after the cut: not read
    assert contraste(candle(), [*TRADES, later], 3).motivos == (), "R13 | after the cut"


def test_r13_only_its_instrument_and_every_reception_of_the_minute() -> None:
    """F5E3C2-14: every trade of the minute counts, whenever it was received; the window is
    only how the base reads them (with the flag adelantada for those before it)."""
    elsewhere = trade(10, 7, "500", symbol="ETH-USDT")
    assert contraste(candle(), [*TRADES, elsewhere], 3).motivos == (), "R13 | another instrument"
    edge = M - VENTANA
    for received in (edge, edge - timedelta(microseconds=1), M - timedelta(seconds=301)):
        early = trade(10, 7, "99", size="0", recibido=received)
        result = contraste(candle(), [*TRADES, early], 3)
        assert result.operaciones == 5 and result.motivos == (), f"R13 | {received}: {result}"
    # the reviewer's case: a 99 received 301 s before the minute changes the aggregates
    one = [trade(10, 1, "99", recibido=M - timedelta(seconds=301)), trade(20, 2, "100")]
    result = contraste(candle(o="100", h="100", lo="100", c="100", v="1"), one, 3)
    assert result.motivos == ("apertura", "minimo", "volumen"), f"R13 | {result}"


def test_r13_the_same_check_in_any_decimal_context_of_the_caller() -> None:
    """F5E3C2-13: the sum is exact in the module's own context, whatever the caller's."""
    from decimal import Inexact, InvalidOperation, Rounded, localcontext

    tiny = "0." + "0" * 69 + "1"
    cases = [
        ([trade(10, 1, "100", size="1.234"), trade(20, 2, "100", size="0.001")], "1.235"),
        ([trade(10, 1, "100", size="1"), trade(20, 2, "100", size=tiny)], "1" + tiny[1:]),
    ]
    for rows, volume in cases:
        exact = contraste(candle(o="100", h="100", lo="100", c="100", v=volume), rows, 3)
        assert exact.motivos == () and exact.volume == D(volume), f"R13 | {exact}"
        for prec in (3, 28, 60, 80):
            for rounding in ("ROUND_DOWN", "ROUND_HALF_EVEN", "ROUND_UP"):
                for traps in ([], [Inexact, Rounded]):
                    with localcontext(prec=prec, rounding=rounding, traps=traps):
                        got = contraste(
                            candle(o="100", h="100", lo="100", c="100", v=volume), rows, 3
                        )
                    assert got == exact, f"R13 | prec {prec} {rounding} {traps}: {got}"
    with localcontext(traps=[]):  # a caller that would take '5.1.2' as NaN
        try:
            contraste(candle(), [trade(10, 1, "5.1.2")], 3)
        except InvalidOperation:
            pass
        else:
            raise AssertionError("R13 | an amount that is not a number gave a check")


def test_r11_to_r13_a_minute_without_a_cut_left_out_or_checked() -> None:
    assert comprobar(candle(), BATCHES, [], [], TRADES) is None, "R11 | not covered: no check"
    cover = [abierta(1, 7, -10)]
    gap = comprobar(candle(), BATCHES, cover, [(at(10), at(20), 2)], TRADES)
    assert gap is not None and gap.resultado is None and gap.corte.lote == 3, f"R12 | {gap}"
    late = comprobar(candle(), BATCHES, cover, [(at(10), at(20), 4)], TRADES)
    assert late is not None and late.resultado is not None, f"R12 | after the cut: {late}"
    assert late.resultado.resultado == "compatible", f"R13 | {late}"
