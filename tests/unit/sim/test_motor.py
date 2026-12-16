"""The replay of one position (02 §7.2.2 to §7.2.6). Rule S24, with S21 and S22."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from kbot.ledger.book import Book, LedgerError, aplicar
from kbot.ledger.entries import EntryError
from kbot.ledger.events import Apertura, Reserva
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Comision, Futuros, Libro, Nivel
from kbot.sim.marca import CanalPeriodico, CanalSucesos
from kbot.sim.motor import Mercado, MotorError, Plan, Simulacion, TasaFunding, ValorMark, simular
from kbot.sim.ordenes import Operacion, VelaLast
from kbot.sim.posicion import Posicion
from kbot.sim.tiempos import Tiempos

T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
S = timedelta(seconds=1)
TIEMPOS = Tiempos(L=2 * S, V=5 * S, lam=S / 5, c=S / 2, delta=S, ejecucion=10 * S)
Q = S / 10
NO_FEE = Comision(D("0"), "conjunto:prueba")
FUT = Futuros("TESTUSDTM", D("1"))


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def book_(book: Book, event) -> Book:
    """A fixture event booked; a refusal is a broken rule (S5), not a harness error."""
    try:
        return aplicar(book, replace(event, event_id=f"t:{event.key}"))[1]
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error


def position(reserved: str = "1000", direction: int = 1) -> Posicion:
    book = book_(Book(), Apertura(T0, "apertura", D("10000")))
    book = book_(book, Reserva(T0, "reserva", "o1", "p", D(reserved)))
    return Posicion("p", FUT, direction, book)


def plan(contracts: int = 2, stop: str = "95", target: str | None = "110") -> Plan:
    return Plan(
        entrada="o1",
        stop_id="s1",
        t_d=at(1),
        aprobada=D(contracts),
        reservada=D("1000"),
        stop=D(stop),
        comision=NO_FEE,
        objetivo_id="t1" if target is not None else None,
        objetivo=D(target) if target is not None else None,
        r_mod=D("0.0012"),
    )


def received(c: str, seconds: float, bid: str = "99", ask: str = "100") -> LibroRecibido:
    libro = Libro(c, (Nivel(D(bid), D("50")),), (Nivel(D(ask), D("50")),))
    return LibroRecibido(libro, at(seconds), True)


def op(seq: int, tau: float, price: str) -> Operacion:
    return Operacion(at(tau), D(price), seq, at(tau + 2), at(tau + 2))


def market(ops=(), books=None, proofs=None, marks=(), funding=()) -> Mercado:
    return Mercado(
        operaciones=tuple(ops),
        marks=tuple(marks),
        libros=tuple(books if books is not None else [received("C1", 0)]),
        pruebas_libro=tuple(proofs if proofs is not None else [at(s) for s in range(0, 301)]),
        funding=tuple(funding),
    )


def run(p: Posicion, pl: Plan, m: Mercado, until: float = 300):
    """The replay; a refusal of the ledger inside it is a broken rule (S5)."""
    try:
        return simular(p, pl, m, TIEMPOS, Q, at(until), 24)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error


def test_an_entry_without_a_book_is_cancelled_and_releases_its_reservation() -> None:
    sim = run(position(), plan(), market(proofs=[]))
    assert sim.entrada is not None and sim.entrada.cancelled, "S24 | cancelled at its t_x"
    assert [e.name for e in sim.entrada.events] == ["liberacion"], "S24 | releasing it all"
    assert sim.posicion.cerrada and sim.disparo is None, "S24 | nothing else happens"


def test_the_stop_exits_with_the_book_of_its_t_x_and_cancels_the_target() -> None:
    books = [received("C1", 0), received("C2", 21, bid="94.5")]
    sim = run(position(), plan(), market([op(1, 10, "96"), op(2, 20, "95")], books))
    assert sim.disparo is not None and sim.disparo.cruce == at(20), "S24 | the crossing"
    assert sim.posicion.cerrada and sim.posicion.res == D("-11"), (
        "S24 | two contracts closed at 94.5"
    )
    path = sim.recorrido
    assert path is not None and path.completo, "S24 | the path of the stop exit is complete"
    assert (path.t_lib, path.t_d, path.t_x, path.t_con) == (
        at(22),
        at(22.1),
        at(22.3),
        at(22.8),
    ), "S24 | t_lib, t_d = t_lib + q, t_x = t_d + lambda, t_con = t_x + c"


def test_the_target_closes_and_the_stop_known_cancelled_does_not_trigger() -> None:
    sim = run(position(), plan(), market([op(1, 10, "111"), op(2, 13, "94")]))
    assert sim.posicion.cerrada and sim.posicion.res == D("20"), "S24 | the target at 110"
    assert sim.disparo is None, "S24 | the system knew it closed before the stop crossed"


def test_a_stop_without_a_book_waits_for_a_new_one() -> None:
    proofs = [at(s) for s in range(0, 16)] + [at(40)]
    books = [received("C1", 0), received("C2", 40, bid="93")]
    sim = run(position(), plan(), market([op(1, 20, "95")], books, proofs))
    assert sim.posicion.cerrada and sim.posicion.res == D("-14"), "S24 | at the new book"
    assert sim.recorrido is not None and sim.recorrido.t_x == at(40.2), (
        "S24 | its next attempt is the new book plus lambda"
    )
    waiting = run(position(), plan(), market([op(1, 20, "95")], books, proofs), until=30)
    assert not waiting.posicion.cerrada, "S24 | until then it stays open"
    assert waiting.recorrido is not None and waiting.recorrido.espera == "libro", (
        "S24 | and its path says what it waits for"
    )


def test_a_short_is_liquidated_by_the_first_mark_that_reaches_its_price() -> None:
    marks = [ValorMark(at(5), D("199"), at(7)), ValorMark(at(6), D("199.8"), at(8))]
    pl = plan(contracts=1, stop="250", target=None)
    books = [received("C1", 0, bid="100", ask="101")]
    sim = run(position(direction=-1), pl, market(books=books, marks=marks))
    assert sim.posicion.cerrada and sim.posicion.res == D("-100"), "S21 | the margin is lost"
    assert [a.suceso for a in sim.asentados][-1] == f"mark:{at(6):%Y%m%dT%H%M%S%fZ}", (
        "S21 | at the tau of that mark"
    )


def test_each_t_k_after_the_entry_is_settled_with_the_mark_of_t_k() -> None:
    marks = [ValorMark(at(60), D("100"), at(62))]
    funding = [TasaFunding(at(0), D("0.0001")), TasaFunding(at(60), D("0.0001"))]
    sim = run(position(), plan(), market(marks=marks, funding=funding))
    assert not sim.posicion.cerrada and sim.posicion.res == D("-0.02"), (
        "S21 | only the T_k after the entry, paid by the long"
    )


def test_a_t_k_and_a_stop_exit_in_the_same_minute_compete_and_the_worst_is_booked() -> None:
    marks = [ValorMark(at(60), D("100"), at(62))]
    funding = [TasaFunding(at(60), D("0.0001"))]
    ops = [op(1, 58.5, "95")]  # released at 60.5: t_x = 60.8, in the minutes of T_k
    sim = run(position(), plan(), market(ops, marks=marks, funding=funding))
    assert len(sim.resoluciones) == 1 and sim.resoluciones[0].acotada, (
        "S22 | one component, bounded: closed in both branches"
    )
    assert sim.posicion.res == D("-2.02"), "S22 | the worst: the funding paid before the exit"


def test_the_stop_is_supervised_with_the_last_never_with_the_mark() -> None:
    marks = [ValorMark(at(20), D("94"), at(22))]  # the mark crosses the stop, the last does not
    sim = run(position(), plan(), market([op(1, 20, "96")], marks=marks))
    assert sim.disparo is None and not sim.posicion.cerrada, "S24 | the mark never triggers it"


def test_procesado_hasta_is_the_mark_of_all_channels_and_a_quiet_mark_holds_it() -> None:
    last = CanalSucesos("last", tuple(at(s) for s in range(0, 101)))
    mark = CanalPeriodico("mark", tuple((at(s), at(s + 1)) for s in range(0, 30)))
    m = replace(market(), canales=(last, mark))
    sim = run(position(), plan(), m, until=100)
    assert sim.procesado_hasta == at(29), "S24 | the quiet mark holds W, so it blocks"
    healthy = replace(m, canales=(last,))
    assert run(position(), plan(), healthy, until=100).procesado_hasta == at(98), (
        "S24 | a healthy channel without operations advances by time: t - L"
    )


# replay with candles (02 §7.2.5) -------------------------------------------------------------


def vela(minute: int, high: str, low: str, released: float) -> VelaLast:
    start = at(60 * minute)
    return VelaLast(start, D(high), D(low), at(released), at(released))


def candles(velas, books=None) -> Mercado:
    return replace(market(books=books), velas=tuple(velas), solo_velas=True)


def test_the_candle_of_the_placing_minute_never_executes_the_target() -> None:
    """t_act is 1.9 s: the candle of minute 0 crosses 110 but may be earlier; minute 1's does."""
    sim = run(position(), plan(), candles([vela(0, "111", "99", 61), vela(1, "112", "99", 121)]))
    (target,) = [a for a in sim.asentados if a.suceso.startswith("objetivo:")]
    assert target.suceso.startswith("objetivo:vela:20261211T120100"), (
        "S24 | the target executes with the candle of minute 1"
    )
    assert target.t_eco == at(90) and target.eventos[0].at == target.t_con == at(121.5), (
        "S24 | its minute stands for it, and the ledger books it when its candle is known"
    )
    assert sim.posicion.cerrada and sim.posicion.res == D("20"), "S24 | two contracts at 110"


def test_a_candle_triggers_the_stop_at_its_release() -> None:
    books = [received("C1", 0), received("C2", 100, bid="94.5")]
    sim = run(
        position(), plan(), candles([vela(0, "101", "99", 61), vela(1, "101", "94", 122)], books)
    )
    d = sim.disparo
    assert d is not None and not d.precautoria and (d.instante, d.cruce) == (at(122), at(60)), (
        "S24 | triggered at the release of the candle, crossing from the start of its minute"
    )
    assert sim.posicion.cerrada and sim.posicion.res == D("-11") and not sim.sin_cota, (
        "S24 | the exit with the book of its t_x"
    )


def test_the_candle_of_the_supervision_minute_is_a_precautionary_exit() -> None:
    books = [received("C1", 0), received("C2", 50, bid="94.5")]
    sim = run(position(), plan(), candles([vela(0, "101", "94", 62)], books))
    d = sim.disparo
    assert d is not None and d.precautoria and d.cruce == at(1.7), (
        "S24 | the candle of minute 0 triggers it, from the start of the supervision"
    )
    assert sim.posicion.cerrada and sim.sin_cota, (
        "S24 | its two branches differ in residual state: unbounded, and the exit stays booked"
    )


def test_a_replay_uses_the_operations_or_the_candles() -> None:
    mixed = replace(market([op(1, 10, "96")]), velas=(vela(1, "101", "94", 122),))
    try:
        run(position(), plan(), mixed)
    except MotorError:
        return
    raise AssertionError("S24 | a replay with both operations and candles is refused")


def _slow_short(mark_tau: float) -> Simulacion:
    """A short of one contract with a lambda of 100 s, so that the minutes order the events
    (§7.2.6, C2): the entry at 101 with the book of 98; the stop at 150 crossed at 105 and
    triggered at its release, 107, acting at 207.1 with the book of 205 (ask 160); a mark
    that reaches P_liq at ``mark_tau``."""
    slow = replace(TIEMPOS, lam=100 * S)
    books = [
        received("C1", 98, bid="100", ask="101"),
        received("C2", 205, bid="150", ask="160"),
        received("C3", 380),
    ]
    marks = (ValorMark(at(mark_tau), D("199.8"), at(mark_tau + 0.5)),)
    m = market([op(1, 105, "150")], books, proofs=[at(s) for s in range(0, 401)], marks=marks)
    pl = plan(contracts=1, stop="150", target=None)
    try:
        return simular(position(direction=-1), pl, m, slow, Q, at(400), 24)
    except (LedgerError, EntryError) as error:
        raise AssertionError(f"S5 | el ledger rechaza: {error}") from error


def test_a_mark_between_the_trigger_and_the_execution_liquidates_first() -> None:
    sim = _slow_short(150)
    assert sim.disparo is not None and sim.disparo.instante == at(107), "S21 | triggered at 107"
    assert not sim.resoluciones, "S21 | 12:02:30 and 12:03:27 are ordered: nothing competes"
    assert sim.posicion.res == D("-100"), (
        "S21 | the mark of 150 liquidates before the exit of 207.1: the margin is lost"
    )


def test_an_exit_before_the_mark_closes_and_nothing_is_liquidated() -> None:
    sim = _slow_short(300)
    assert sim.posicion.res == D("-60"), "S21 | bought back at 160 at 207.1"
    names = [e.name for a in sim.asentados for e in a.eventos]
    assert "liquidacion" not in names, "S21 | the mark of 300 finds it closed"
