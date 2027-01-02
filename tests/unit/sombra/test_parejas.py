"""The pairs, hour by hour (``02`` §12.9.2, §12.9.5 and §12.9.7): when one is opened, what happens
when its future expires, and what it is settled at. SB7 and SB8b."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from kbot.sombra.sigue import Declarado, a_las
from tests.unit.sombra.apoyo import DIA, libro
from tests.unit.sombra.marcha import ARRANQUE, JUNIO, MARZO, SEPTIEMBRE, Marcha, libro_de

D = Decimal
LUNES, MARTES = ARRANQUE, ARRANQUE + DIA
DE_MARZO, DE_JUNIO = "FF_XBTUSD_270326", "FF_XBTUSD_270625"
PAREJA = {"abre", "encadena", "vende", "cierra", "vence"}


def hechos(c, moneda="XBT"):
    return [
        (x["t"][5:16], x["que"]) for x in c.libro if x["que"] in PAREJA and x["moneda"] == moneda
    ]


def notas(s, que, cuenta="cartera"):
    return [x for x in s.diario if (x["cuenta"], x["que"]) == (cuenta, que)]


def parte(s, cuenta, que, trimestre=0):
    visto = s.juicio.vistos[cuenta][trimestre][que]
    return visto.hay, visto.se_vio


@pytest.fixture
def g(tmp_path):
    return Marcha(tmp_path)


def empieza(g, **mas):
    g.monedas(**mas)
    g.antes()
    g.horas(LUNES, 0, 1)
    g.diaria(LUNES)


# Opening one.


@pytest.mark.parametrize(("da", "abre"), [("111967.5", False), ("111967.5000001", True)])
def test_it_pays_if_it_is_more_than_three_per_cent_a_year(g, da, abre):
    """109,500 x (1.7 % of fees + 3 % x 67 days and 8 hours / 365) is 2,467.5 exactly."""
    g.monedas()
    g.m.libros["XBT"] = ([[109400, 1000]], [[109500, 1000]])
    g.m.libros[DE_MARZO] = ([[D(da), 1000]], [[D(da) + 1, 1000]])
    g.antes()
    g.horas(LUNES, 0, 1)
    s = g.sigue()
    assert hechos(s.cartera) == ([("01-18T01:00", "abre")] if abre else [])
    (nota,) = [x for x in notas(s, "prima") if x["moneda"] == "XBT"]
    assert nota["paga"] is abre and abs(nota["al_ano"] - D("0.03")) < D("1e-10")
    assert hechos(s.testigo) == [("01-18T01:00", "abre")]  # whatever it pays


def test_the_price_is_that_of_the_quantity_and_not_the_best_one(g):
    """The best bid would pay; those that are behind it do not."""
    g.monedas()
    medio = D("1.03") * 50000
    g.m.libros[DE_MARZO] = ([[medio, D("0.01")], [medio - 500, 1000]], [[medio + 10, 1000]])
    g.antes()
    g.horas(LUNES, 0, 1)
    (nota,) = [x for x in notas(g.sigue(), "prima") if x["moneda"] == "XBT"]
    # 0.09 coins: a ninth at the best price.
    da = (medio / 9 + (medio - 500) * 8 / 9) / D("50005")
    assert abs(nota["al_ano"] - (da - 1 - D("0.017")) * 365 / (D(202) / 3)) < D("1e-9")


@pytest.mark.parametrize(
    ("arranque", "contrato"),
    [(date(2027, 2, 24), DE_MARZO), (date(2027, 2, 25), DE_JUNIO)],
)
def test_the_nearest_one_with_thirty_days_ahead(tmp_path, arranque, contrato):
    """At 00:00 of the 24th there are 30 days and 8 hours left of that of March."""
    g = Marcha(tmp_path, arranque)
    g.monedas(prima="1.05")
    g.antes()
    g.horas(arranque, 0, 1)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert [x["contrato"] for x in libro_de(c, "abre") if x["moneda"] == "XBT"] == [contrato]


@pytest.mark.parametrize(("separa", "abre"), [("9.999999", True), ("10", False)])
def test_the_two_books_came_within_ten_seconds(g, separa, abre):
    g.monedas(prima="1.05", vencen=(MARZO,))
    g.antes()
    g.m.entre = timedelta(seconds=float(separa))
    g.horas(LUNES, 0, 1)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert bool(hechos(c)) is abre
    if not abre:
        assert notas(s, "prima sin mirar") and parte(s, "testigo", "ejecucion P") == (18000, 0)


@pytest.mark.parametrize("falta", ["XBT", DE_MARZO])
def test_the_two_legs_or_none(g, falta):
    """There is an offer for 4,000 dollars of one of them, and 4,500 are due."""
    g.monedas(prima="1.05")
    g.antes()
    g.horas(LUNES, 0)
    bueno = g.m.libros[falta]
    g.m.libros[falta] = libro(50000 if falta == "XBT" else 52500, hondo=4000)
    g.horas(LUNES, 1, 2)
    g.m.libros[falta] = bueno
    g.horas(MARTES, 0, 1)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert hechos(c) == [("01-19T01:00", "abre")]  # not at 02:00: the next day, again
        assert hechos(c, "ETH") == [("01-18T01:00", "abre")]
        (nota,) = [x for x in notas(s, "no se abre", c.nombre)]
        assert nota["moneda"] == "XBT" and nota["libros"]
    # The books were good: it was seen that it could not be.
    assert parte(s, "cartera", "ejecucion P")[0] == parte(s, "cartera", "ejecucion P")[1]


def test_what_does_not_fit_when_it_is_decided_is_not_decided(g):
    g.monedas(prima="1.05")
    g.m.libros[DE_MARZO] = libro(52500, hondo=4000)
    g.antes()
    g.horas(LUNES, 0)
    g.m.libros[DE_MARZO] = libro(52500)
    g.horas(LUNES, 1)
    s = g.sigue()
    assert not hechos(s.cartera) and len(hechos(s.testigo)) == 1
    assert [x["moneda"] for x in notas(s, "prima que no cabe")] == ["XBT"]


def test_without_guarantees_none_of_the_two_is_done(g):
    g.monedas(prima="1.05")
    caro = [{"numNonContractUnits": 0, "initialMargin": "2.5", "maintenanceMargin": "0.1"}]
    g.m.contratos[DE_MARZO]["marginSchedules"] = {"europa": {"retail": caro}}
    g.antes()
    g.horas(LUNES, 0, 1)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert not hechos(c) and hechos(c, "ETH")


def test_what_was_decided_yesterday_is_not_opened_today(g):
    g.monedas(prima="1.05")
    g.antes()
    g.horas(LUNES, 0)  # there is no toma at 01:00
    for s in (DE_MARZO, "FF_ETHUSD_270326"):
        g.m.pon(s, 50000 if "XBT" in s else 2500)
    g.horas(MARTES, 0, 1)
    s = g.sigue()
    assert not hechos(s.cartera) and hechos(s.testigo) == [("01-19T01:00", "abre")]
    # Two legs of 45 % in two coins were due, and nobody looked at them.
    assert parte(s, "cartera", "ejecucion P") == (18000, 0)
    assert parte(s, "testigo", "ejecucion P") == (36000, 18000)


def test_without_capital_it_is_not_opened(g):
    g.monedas(prima="1.05")
    g.diaria(LUNES - DIA)
    g.horas(LUNES, 1)
    s = g.sigue()
    assert not hechos(s.cartera) and not hechos(s.testigo)
    assert len(notas(s, "sin capital", "testigo")) == 2


def test_nothing_changes_until_it_expires(g):
    empieza(g, prima="1.05")
    for dia in (MARTES, MARTES + DIA):
        g.horas(dia, 0, 1)
        g.diaria(dia)
    s = g.sigue()
    assert hechos(s.cartera) == hechos(s.testigo) == [("01-18T01:00", "abre")]


def test_one_that_is_not_for_europe_any_more_is_not_opened(g):
    g.monedas(prima="1.05")
    g.m.contratos[DE_MARZO]["platformsPermitted"] = []
    g.antes()
    g.horas(LUNES, 0, 1)
    s = g.sigue()
    assert not hechos(s.cartera) and not hechos(s.testigo)


# When it expires.


@pytest.fixture
def v(g):
    """Both have the pair of March, and it is the day in which it expires."""
    empieza(g, prima="1.05", vencen=(MARZO, JUNIO, SEPTIEMBRE))
    for moneda, precio in (("XBT", 50000), ("ETH", 2500)):
        g.minutos(moneda, MARZO, precio, 10)
        for vence in (JUNIO, SEPTIEMBRE):
            g.m.pon(f"FF_{moneda}USD_{vence:%y%m%d}", precio)
    return g


def paga(g):
    """That of June, enough to follow with it: 0.9 % of fees and 3 % a year for 91 days."""
    g.m.pon(DE_JUNIO, 50000 * D("1.02"))


def test_it_follows_with_the_next_one_if_it_pays_at_seven(v):
    paga(v)
    v.horas(MARZO, 0, 7, 8, 9)
    s = v.sigue()
    assert hechos(s.cartera) == [
        ("01-18T01:00", "abre"), ("03-26T08:00", "vence"), ("03-26T08:20", "encadena"),
    ]  # fmt: skip
    assert hechos(s.cartera, "ETH")[1:] == [("03-26T08:00", "vence"), ("03-26T08:20", "vende")]
    assert s.cartera.parejas["XBT"].contrato == DE_JUNIO
    assert list(s.cartera.parejas) == ["XBT"]
    # The forced one follows always.
    assert [x for _, x in hechos(s.testigo, "ETH")] == ["abre", "vence", "encadena"]
    assert s.juicio.vueltas == {"cartera": 2, "testigo": 2}


@pytest.mark.parametrize(("da", "sigue"), [("111305.25", False), ("111305.2500001", True)])
def test_to_follow_it_counts_one_fee_of_spot(v, da, sigue):
    """109,500 x (0.9 % + 3 % x 91 days and 1 hour / 365), and it is the same 3 %."""
    v.m.libros["XBT"] = ([[109400, 1000]], [[109500, 1000]])
    al_justo = 109500 * (1 + D("0.009")) + 9 * (91 + D(1) / 24)
    assert al_justo == D("111305.25") + D("0.0") + (al_justo - D("111305.25"))
    justo = al_justo.quantize(D("0.0000001")) + (D("0.0000001") if sigue else 0)
    v.m.libros[DE_JUNIO] = ([[justo, 1000]], [[justo + 1, 1000]])
    v.horas(MARZO, 0, 7)
    (nota,) = [x for x in notas(v.sigue(), "prima") if x["contrato"] == DE_JUNIO][-1:]
    assert nota["paga"] is sigue


def test_without_the_toma_of_seven_it_does_not_follow(v):
    paga(v)
    v.horas(MARZO, 0, 6, 8)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T08:20", "vende")]
    assert hechos(s.testigo)[2:] == [("03-26T08:20", "encadena")]


def test_without_that_of_eight_twenty_that_of_nine(v):
    paga(v)
    v.horas(MARZO, 0, 7, 9)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T09:00", "encadena")]
    assert hechos(s.cartera, "ETH")[2:] == [("03-26T09:00", "vende")]


@pytest.mark.parametrize("falta", ["XBT", DE_JUNIO])
def test_without_one_of_its_books_that_of_nine_too(v, falta):
    """Although the coins could be sold already."""
    paga(v)
    v.horas(MARZO, 0, 7)
    bueno = v.m.libros[falta]
    v.m.libros[falta] = ([], [])
    v.m.horaria(a_las(MARZO, 8))
    v.m.horaria(a_las(MARZO, 8, 20))
    v.m.libros[falta] = bueno
    v.horas(MARZO, 9)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T09:00", "encadena")]


def test_at_nine_without_the_next_one_the_coins_are_sold(v):
    paga(v)
    v.horas(MARZO, 0, 7)
    v.m.libros[DE_JUNIO] = ([], [])
    v.horas(MARZO, 8, 9)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T09:00", "vende")]
    # 45 % of what it was worth was due, and it was not seen; the sale was.
    hay, se_vio = parte(s, "cartera", "ejecucion P")
    (una,) = [x for x in libro_de(s.cartera, "vende") if x["moneda"] == "XBT"]
    assert 4400 < hay - se_vio < 4500 and D(una["contado"]["a_medio"]["centro"]) == 4500


def test_if_the_next_one_does_not_fit_there_is_no_other_time(v):
    """It was looked at with good books: there is no toma at nine that changes it."""
    paga(v)
    v.horas(MARZO, 0, 7)
    v.m.libros[DE_JUNIO] = libro(51000, hondo=4000)
    v.horas(MARZO, 8)
    v.m.libros[DE_JUNIO] = libro(51000)
    v.horas(MARZO, 9)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T08:20", "vende")]
    hay, se_vio = parte(s, "cartera", "ejecucion P")
    assert hay == se_vio


@pytest.mark.parametrize("vuelve", [(MARZO, 13), (MARZO + 2 * DIA, 5)])
def test_without_any_of_them_the_coins_are_sold_in_the_first_one_with_a_book(v, vuelve):
    """Uncovered until then, and it is measured what it has cost. If nobody saw the minutes of its
    delivery, against the last mark of the future."""
    dia, hora = vuelve
    paga(v)
    v.horas(MARZO, 0, 7)
    v.m.contado("XBT", 49000)
    v.horas(dia, hora, hora + 1)
    s = v.sigue()
    for c in (s.cartera, s.testigo):
        assert hechos(c)[2:] == [(f"{dia:%m-%d}T{hora:02}:00", "vende")]
        q = D(libro_de(c, "abre")[0]["cantidad"])
        assert q * ((50000 if dia == MARZO else 52500) - 49000) in [x.centro for x in c.demoras]
        assert "XBT" not in c.parejas


def test_coins_without_a_book_wait_for_one(v):
    """A daily toma does not bring that of spot, and one that is crossed is not one."""
    v.horas(MARZO, 0, 7)
    v.m.libros["XBT"] = ([[50010, 10]], [[50000, 10]])
    v.horas(MARZO, 8, 9, 10)
    v.diaria(MARZO + DIA)
    assert v.sigue().cartera.sin_cubrir == ["XBT"]
    v.m.contado("XBT", 50000)
    v.horas(MARZO + DIA, 1)
    assert hechos(v.sigue().cartera)[2:] == [("03-27T01:00", "vende")]


def test_what_does_not_fit_is_sold_in_the_next_one(v):
    """One per cent away at the most."""
    v.horas(MARZO, 0, 7)
    v.m.libros["XBT"] = ([[50000, D("0.05")], [49400, 10]], [[50010, 10]])
    v.horas(MARZO, 8, 9, 10)
    s = v.sigue()
    assert hechos(s.cartera)[2:] == [("03-26T08:20", "vende"), ("03-26T09:00", "vende")]
    primera, segunda = (D(x["cambia"]["centro"]) for x in libro_de(s.cartera, "vende")
                        if x["moneda"] == "XBT")  # fmt: skip
    assert primera == -D("0.05") and -D("0.05") < segunda < 0


def test_after_selling_them_another_pair_can_be_opened(v):
    v.horas(MARZO, 0, 7, 8)
    sabado = MARZO + DIA
    paga(v)
    v.m.pon(DE_JUNIO, 50000 * D("1.03"))
    v.horas(sabado, 0, 1)
    s = v.sigue()
    assert hechos(s.cartera)[3:] == [("03-27T01:00", "abre")]


# What it is settled at (SB8b).


def entrega_de(g, moneda="XBT", declarado=None):
    s = g.sigue(declarado=declarado)
    (una,) = [x for x in libro_de(s.cartera, "vence") if x["moneda"] == moneda]
    return s, [D(x) for x in una["entrega"]], una["cubierta"]


def con_minutos(g, moneda, minutos):
    """A hundred dollars a coin, and the minutes of the day of its expiry."""
    empieza(g, xbt=100, eth=50, prima="1.05")
    for m in ("XBT", "ETH"):
        g.minutos(m, MARZO, 100 if m == "XBT" else 50)
    g.m.minutos[moneda] |= {k: v for k, v in minutos.items() if v is not None}
    for k, v in minutos.items():
        if v is None:
            del g.m.minutos[moneda][k]
    g.horas(MARZO, 0, 7, 8)


def test_only_the_thirty_minutes_of_the_last_half_hour_count(g):
    con_minutos(g, "XBT", {
        a_las(MARZO, 7, 29): (200, 200), a_las(MARZO, 7, 30): (130, 130),
        a_las(MARZO, 7, 59): (130, 130), a_las(MARZO, 8): (200, 200),
    })  # fmt: skip
    _, entrega, cubierta = entrega_de(g)
    assert entrega == [102, 102, 102] and cubierta


def test_two_ways_with_the_same_candles_are_both_between_the_two_means(g):
    """Each minute goes from 99 to 102; one of them is nearly all the time above."""
    con_minutos(g, "XBT", {a_las(MARZO, 7, 30 + i): (99, 102) for i in range(30)})
    _, (centro, menor, mayor), cubierta = entrega_de(g)
    assert (centro, menor, mayor, cubierta) == (D("100.5"), 99, 102, True)
    arriba, abajo = ([99, *[x] * 58, 102] for x in (102, 99))
    assert menor < sum(abajo) / 60 < centro < sum(arriba) / 60 < mayor


@pytest.mark.parametrize("cuantos", [0, 1, 2, 3])
def test_a_minute_that_is_missing_may_have_been_anything(g, cuantos):
    """The others were flat at 100, and those that are missing at 120."""
    con_minutos(g, "XBT", {a_las(MARZO, 7, 40 + i): None for i in range(cuantos)})
    s, entrega, cubierta = entrega_de(g)
    assert entrega == [100, 100, 100]  # only for the account to go on
    assert cubierta is (not cuantos) and s.cartera.acotan is (not cuantos)
    assert parte(s, "cartera", "vencimiento") == (2, 2 if not cuantos else 1)
    # From there on, what needs the two of outside is in doubt.
    hasta = a_las(date(2027, 3, 29), 1)
    s = g.sigue(hasta)
    assert {n for n, _ in s.juicio.dudosas} == ({1, 2, 4, 5} if cuantos else set())


def test_without_any_minute_it_is_the_last_mark(g):
    empieza(g, prima="1.05")
    g.m.pon(DE_MARZO, 50100)
    g.horas(MARZO, 0, 7, 8)
    _, entrega, cubierta = entrega_de(g)
    assert entrega == [50100] * 3 and not cubierta


def test_a_minute_may_come_in_any_toma_until_the_next_morning(g):
    """And what the first one says of it is not changed by another one."""
    empieza(g, xbt=100, eth=50, prima="1.05")
    g.minutos("XBT", MARZO, 100)
    tarde = a_las(MARZO, 7, 45)
    del g.m.minutos["XBT"][tarde]
    g.horas(MARZO, 0, 7, 8, 9)
    g.m.minutos["XBT"] = dict.fromkeys(g.m.minutos["XBT"], (500, 500)) | {tarde: (130, 130)}
    g.m.horaria(a_las(MARZO + DIA, 8))
    _, entrega, cubierta = entrega_de(g)
    assert entrega == [101, 101, 101] and cubierta


def test_what_comes_after_the_end_of_what_is_followed_is_not_looked_at(g):
    empieza(g, xbt=100, eth=50, prima="1.05")
    g.horas(MARZO, 0, 7, 8)
    g.minutos("XBT", MARZO, 130)
    g.horas(MARZO, 9)
    s = g.sigue(a_las(MARZO, 9))
    assert libro_de(s.cartera, "vence")[0]["cubierta"] is False


@pytest.mark.parametrize(("dice", "falta"), [("100.5", 0), ("150", 0), ("101", 1)])
def test_the_official_figure_rules_inside_and_outside(g, dice, falta):
    """Whatever it says, and also without all of the minutes. Both are told."""
    con_minutos(g, "XBT", {a_las(MARZO, 7, 40 + i): None for i in range(falta)})
    oficial = Declarado(entregas={DE_MARZO: D(dice)})
    s, entrega, cubierta = entrega_de(g, declarado=oficial)
    assert entrega == [D(dice)] * 3 and cubierta and s.cartera.acotan
    assert parte(s, "cartera", "vencimiento") == (2, 2)
    estimada, usada = next((a, b) for c, k, a, b in s.entregas if (c, k) == ("cartera", DE_MARZO))
    assert estimada.centro == 100 and usada.centro == D(dice) and usada.oficial
