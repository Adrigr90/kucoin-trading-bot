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
from kbot.sim.motor import Mercado, Plan, TasaFunding, ValorMark, simular
from kbot.sim.ordenes import Operacion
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
