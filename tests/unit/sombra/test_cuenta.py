"""The account, event by event (``02`` §12.9.6): SB6, SB8 and the two purses of outside, SB8c."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, localcontext

import pytest

from kbot.core.clock import to_rfc3339
from kbot.sombra.cuenta import (
    CONTEXTO,
    MONEDAS,
    Coste,
    Cuenta,
    Entre,
    Entrega,
    Oferta,
    Pareja,
    cabe,
    entre,
    fija,
    recorre,
)
from kbot.sombra.toma import Libro
from tests.unit.sombra.apoyo import HORA, MINUTO, utc

D = Decimal
T0 = utc(2027, 1, 18)
LUNES = date(2027, 1, 18)
MIL_MILLONES = D(10**9)
CASI_NADA = D("1e-30")
FF = {"XBT": "FF_XBTUSD_270326", "ETH": "FF_ETHUSD_270326"}
SIGUIENTE = {"XBT": "FF_XBTUSD_270625", "ETH": "FF_ETHUSD_270625"}


@pytest.fixture(autouse=True)
def _con_sus_decimales():
    with localcontext(CONTEXTO):
        yield


def libro(compras, ventas, t=T0):
    """Of pairs of price and quantity; a price by itself has room for everything."""
    lados = [
        tuple((D(str(x[0])), D(str(x[1]))) for x in (y if isinstance(y, list) else [(y, 10**9)]))
        for y in (compras, ventas)
    ]
    return Libro(*lados, t, t)


def exacto(precio):
    """A book without a distance: what is paid is the middle."""
    return libro(precio, precio)


EUROPEA = (D("0.1"), D("0.05"))


def cuenta(usd=10000, *, perpetuos=(), monedas=None, tabla=EUROPEA):
    """One that already has something, as it would be between two events."""
    c = Cuenta("cartera", MIL_MILLONES, T0)
    marcas = {s: D(str(p)) for s, _, p in perpetuos}
    c.sabe("una", marcas | {FF["XBT"]: D(100), FF["ETH"]: D(10)}, {"XBT": D(100), "ETH": D(10)})
    c.niveles = {s: ((D(0), *tabla),) for s in [*marcas, *FF.values(), *SIGUIENTE.values()]}
    c.empieza_la_hora({s: D(0) for s in marcas})
    for s, q, p in perpetuos:
        opera(c, s, q, p)
    for b in c.bolsas.values():
        b.usd = b.valor = D(usd)
        b.monedas |= {m: D(str(q)) for m, q in (monedas or {}).items()}
    c.operaciones.clear()
    return c


def opera(c, contrato, q, precio, *, t=T0, pieza="A", oferta=None):
    oferta = oferta or Oferta(exacto(precio))
    return c.opera(t, pieza, contrato, oferta, D(str(q)), LUNES, D(str(q)))


def usd(c, bolsa="centro"):
    return c.bolsas[bolsa].usd


def casi(x):
    return pytest.approx(D(str(x)), abs=D("1e-20"))


# The book (SB6).


@pytest.mark.parametrize(
    ("pide", "hecho", "dinero"),
    [
        ("1", "1", "100.5"),
        ("2", "2", "201"),  # the whole of the first price
        ("3", "3", "301.9"),
        ("7", "7", "705.5"),  # everything that there is inside the limit
        ("8", "7", "705.5"),  # the one at 101.1 is further than 1 % from the middle
    ],
)
def test_an_order_walks_the_book_up_to_the_limit(pide, hecho, dinero):
    b = libro([("99.5", 1)], [("100.5", 2), ("100.9", 5), ("101.1", 50)])
    assert b.medio == 100
    assert recorre(b.ventas, D(pide), b.medio) == (D(hecho), D(dinero))
    assert cabe(b, D(pide)) == (D(hecho) == D(pide))
    assert recorre(b.ventas, D("57"), None) == (57, D("705.5") + 50 * D("101.1"))  # to value it


def test_the_limit_itself_is_still_inside_on_both_sides():
    b = libro([("99.5", 1), (99, 1), ("98.999", 9)], [("100.5", 1), (101, 1), ("101.001", 9)])
    assert cabe(b, D(2)) and not cabe(b, D("2.001"))
    assert cabe(b, D(-2)) and not cabe(b, D("-2.001"))


def test_what_one_piece_takes_from_a_book_the_next_one_does_not_find():
    """C first and then A, with the same toma (§12.9.5)."""
    c = cuenta()
    oferta = Oferta(libro([("99.9", 3)], [("100.1", 3), ("100.2", 3)]))
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    assert opera(c, "PF_XUSD", 4, None, pieza="C", oferta=oferta) == 4
    assert opera(c, "PF_XUSD", 4, None, oferta=oferta) == 2  # two are left, at the second price
    assert [x.coste.pagado.centro for x in c.operaciones] == [D("400.5"), D("200.4")]
    assert opera(c, "PF_XUSD", 1, None, oferta=oferta) == 0
    assert opera(c, "PF_XUSD", -3, None, oferta=oferta) == -3  # the other side is whole


def test_if_one_piece_buys_what_the_other_one_sells_both_pay():
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    oferta = Oferta(libro("99.9", "100.1"))
    opera(c, "PF_XUSD", 5, None, pieza="C", oferta=oferta)
    opera(c, "PF_XUSD", -5, None, oferta=oferta)
    assert c.futuros["PF_XUSD"].neta == 0
    assert c.futuros["PF_XUSD"].piezas == {"C": 5, "A": -5}
    assert usd(c) == 10000 - 5 * D("0.2") - 5 * 200 * D("0.0005")
    assert c.exigen(para_abrir=True) == 0


# The five quantities, and each event by itself (SB8).


def test_the_open_result_is_not_money_until_it_is_realised():
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    opera(c, "PF_XUSD", 10, 100)
    fee = D("0.5")
    assert usd(c) == 10000 - fee
    c.sabe("dos", {"PF_XUSD": D(130)}, {})
    assert (usd(c), c.abierto()) == (10000 - fee, 300)
    opera(c, "PF_XUSD", 10, 130)  # the entry is the mean of the net position
    assert c.futuros["PF_XUSD"].entrada == 115
    opera(c, "PF_XUSD", -5, 130)  # what is reduced realises its part, and the entry stays
    assert c.futuros["PF_XUSD"].entrada == 115
    assert usd(c) == 10000 - fee - D("0.65") + 75 - D("0.325")


def test_an_order_that_crosses_to_the_other_side_closes_and_opens():
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    opera(c, "PF_XUSD", 10, 100)
    opera(c, "PF_XUSD", -15, 90)
    assert usd(c) == 10000 - D("0.5") - 100 - D("0.675")
    assert (c.futuros["PF_XUSD"].neta, c.futuros["PF_XUSD"].entrada) == (-5, 90)


@pytest.mark.parametrize(("q", "tasa", "cobra"), [
    (10, "0.02", "-0.2"), (-10, "0.02", "0.2"), (10, "-0.02", "0.2"), (-10, "-0.02", "-0.2"),
])  # fmt: skip
def test_who_is_bought_pays_a_rate_above_zero(q, tasa, cobra):
    c = cuenta(perpetuos=[("PF_XUSD", q, 100)])
    c.empieza_la_hora({"PF_XUSD": D(tasa)})
    c.acaba_la_hora()
    assert usd(c) == 10000 + D(cobra)


def test_of_an_hour_each_position_pays_for_its_part():
    """10 for a quarter of an hour, 30 for the rest; what had accrued is paid when it changes."""
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100)])
    c.empieza_la_hora({"PF_XUSD": D("0.04")})
    opera(c, "PF_XUSD", 20, 100, t=T0 + 15 * MINUTO)
    assert usd(c) == 10000 - D("0.1") - 1  # a fee of 1
    c.acaba_la_hora()
    assert usd(c) == 10000 - D("0.1") - 1 - D("0.9")
    assert c.financiado == {True: 100 * (10 * D("0.25") + 30 * D("0.75")), False: 0}


def test_an_hour_without_its_rate_uses_the_last_one_and_says_so():
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100)])
    c.empieza_la_hora({"PF_XUSD": D("0.02")})
    c.acaba_la_hora()
    c.acaba_la_hora()  # no toma at the beginning of this one
    assert usd(c) == 10000 - D("0.4")
    assert c.financiado == {True: 1000, False: 1000}
    c.empieza_la_hora({"PF_OTROUSD": D(1)})  # there is one, and it says nothing of this contract
    c.acaba_la_hora()
    assert c.financiado == {True: 1000, False: 2000}


def test_what_is_supposed_cannot_make_it_cheaper():
    """A rate that is received, seen for an hour and supposed for another one: of the excess over
    the study only the first counts."""
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100)])
    del_estudio = 1000 * D("0.11") / 8760
    c.empieza_la_hora({"PF_XUSD": D("-0.02")})
    c.acaba_la_hora()
    assert c.financiacion == -D("0.2") - del_estudio
    c.acaba_la_hora()
    assert c.financiacion == -D("0.2") - del_estudio
    c.empieza_la_hora({"PF_XUSD": D("0.02")})
    c.acaba_la_hora()
    c.acaba_la_hora()  # against it, it counts whole
    assert c.financiacion == casi(D("0.2") - 3 * del_estudio)


def test_a_payment_that_is_received_does_not_cover_a_dear_execution():
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    opera(c, "PF_XUSD", 10, None, oferta=Oferta(libro("99", "101")))
    ejecucion = 10 + D("0.505") - 1  # the distance and the fee, less 0.10 %
    assert c.exceso == fija(ejecucion)
    c.empieza_la_hora({"PF_XUSD": D(-5)})
    c.acaba_la_hora()
    assert c.financiacion < -49 and c.exceso == fija(ejecucion)


def test_the_study_charges_each_piece_for_what_it_has_bought():
    """Of one contract A has 10 bought and C 4 sold: the study pays 11 % on 10 and is paid
    nothing for the 4, at the mark that the hour began with."""
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    opera(c, "PF_XUSD", 10, 100)
    opera(c, "PF_XUSD", -4, 100, pieza="C")
    c.empieza_la_hora({"PF_XUSD": D(0)})
    c.sabe("otra", {"PF_XUSD": D(500)}, {})
    c.acaba_la_hora()
    assert c.financiacion == -1000 * D("0.11") / 8760
    assert c.financiado[True] == 600


def test_the_charge_is_on_the_most_that_was_missing_in_the_hour():
    c = cuenta(100, perpetuos=[("PF_XUSD", 10, 100)], tabla=(D(0), D(0)))
    c.empieza_la_hora({"PF_XUSD": D(0)})
    c.sabe("peor", {"PF_XUSD": D(70)}, {})  # 100 - 300
    c.sabe("mejor", {"PF_XUSD": D(95)}, {})
    c.acaba_la_hora()
    assert c.bolsas["centro"].cargo == 200 * D("0.000025")
    c.acaba_la_hora()  # with what there is now, nothing is missing
    assert c.bolsas["centro"].cargo == 200 * D("0.000025")
    c.sabe("peor", {"PF_XUSD": D(80)}, {})
    c.acaba_la_hora()
    c.acaba_la_hora()  # nobody looked in this one: it began with what was missing
    assert c.bolsas["centro"].cargo > 400 * D("0.000025")


def test_the_charge_of_the_study_is_that_of_the_two_ends_of_each_day():
    c = cuenta(100, perpetuos=[("PF_XUSD", 10, 100)], tabla=(D(0), D(0)))
    for _ in range(23):
        c.acaba_la_hora()
    c.sabe("peor", {"PF_XUSD": D(70)}, {})
    c.acaba_la_hora()
    b = c.bolsas["centro"]
    assert b.cargo_estudio == 24 * D("0.000025") * b.falta / 2 and b.falta == 200 + b.cargo
    c.sabe("mejor", {"PF_XUSD": D(100)}, {})
    antes, falta = b.cargo_estudio, b.falta
    for _ in range(24):
        c.acaba_la_hora()
    assert b.cargo_estudio - antes == 24 * D("0.000025") * falta / 2 and b.falta == 0


@pytest.mark.parametrize("primero", ["pierde", "gana"])
def test_a_loss_and_a_gain_are_not_put_together_before_looking(primero):
    """100 dollars, a loss of 500 and a gain of 500: in one order coins are converted."""
    c = cuenta(100, perpetuos=[("PF_PUSD", 10, 100), ("PF_GUSD", 10, 100)], monedas={"XBT": 45})
    opera_ = {"pierde": ("PF_PUSD", -10, 50), "gana": ("PF_GUSD", -10, 150)}
    for cual in (primero, {"pierde": "gana", "gana": "pierde"}[primero]):
        opera(c, *opera_[cual])
    fees = D("0.25") + D("0.75")
    b = c.bolsas["centro"]
    if primero == "gana":
        assert (b.usd, b.monedas["XBT"], b.conversion) == (100 - fees, 45, 0)
    else:
        vende = (400 + D("0.25")) / D("0.998")
        assert b.usd == 500 - D("0.75")
        assert b.monedas["XBT"] == casi(45 - vende / 100)
        assert b.conversion == casi(vende * D("0.002"))


def test_the_coins_are_converted_just_enough_and_bitcoin_goes_first():
    c = cuenta(0, perpetuos=[("PF_XUSD", 10, 100)], monedas={"XBT": 1, "ETH": 50})
    opera(c, "PF_XUSD", -5, 60)  # 200 that are lost, with 100 in bitcoin
    b = c.bolsas["centro"]
    pierde = 200 + 300 * D("0.0005")
    assert b.usd == 0 and b.monedas["XBT"] == 0
    assert b.monedas["ETH"] == casi(50 - (pierde - D("99.8")) / D("0.998") / 10)
    opera(c, "PF_XUSD", -5, D("0.0001"))  # and now not even everything is enough
    assert b.monedas["ETH"] == 0 and b.usd < 0
    assert not c.sin_cota  # the three are still the same one


def test_a_fee_and_a_funding_without_dollars_are_paid_with_coins():
    c = cuenta(0, perpetuos=[("PF_XUSD", 10, 100)], monedas={"XBT": 3})
    c.empieza_la_hora({"PF_XUSD": D("0.1")})
    c.acaba_la_hora()
    b = c.bolsas["centro"]
    assert b.usd == 0 and b.monedas["XBT"] == casi(3 - 1 / D("0.998") / 100)
    queda = b.monedas["XBT"]
    opera(c, "PF_XUSD", -2, 100, t=T0 + HORA)
    assert b.usd == 0 and b.monedas["XBT"] == casi(queda - D("0.1") / D("0.998") / 100)


def test_to_reduce_a_leg_with_the_other_one_open_converts_part_of_the_pair():
    """The future of bitcoin loses what the coins gain. Nothing happens until it is realised."""
    c = con_pareja("XBT", 40, usd=5000)
    antes = usd(c)
    c.sabe("sube", {FF["XBT"]: D(300)}, {"XBT": D(300)})
    assert usd(c) == antes and c.bolsas["centro"].monedas["XBT"] == 40
    c.vence(T0, "XBT", Entrega(D(300), D(300), D(300), cubierta=True))
    falta = 40 * 200 + 12000 * D("0.0005") - antes
    assert usd(c) == 0
    assert c.bolsas["centro"].monedas["XBT"] == casi(40 - falta / D("0.998") / 300)
    assert c.sin_cubrir == ["XBT"] and not c.libre("XBT")


def con_pareja(moneda, q, *, usd=10000, **mas):
    c = cuenta(usd, **mas)
    precio = c.indices[moneda]
    assert c.abre_pareja(T0, moneda, FF[moneda], D(str(q)), exacto(precio), exacto(precio))
    return c


def test_a_pair_is_whole_or_it_is_not():
    """Without room for one of its two legs, without dollars or without a guarantee, nothing
    changes: not even what it would have accrued. That it was refused is in the book."""

    def prueba(c, contado, futuro, q=40):
        antes = json.dumps(c.libro), str(c.bolsas), str(c.futuros), str(c._horas)
        assert not c.abre_pareja(T0, "XBT", FF["XBT"], D(q), contado, futuro)
        dice = c.libro.pop()
        assert (dice["que"], dice["accion"], dice["cantidad"]) == ("rechaza", "abre", str(q))
        assert dice["bolsas"]["centro"][0] == str(c.bolsas["centro"].usd)
        assert (json.dumps(c.libro), str(c.bolsas), str(c.futuros), str(c._horas)) == antes
        assert c.libre("XBT") and not c.operaciones and c.acotan

    hay, corto = exacto(100), libro([(100, 39)], [(100, 39)])
    prueba(cuenta(), corto, hay)
    prueba(cuenta(), hay, corto)
    prueba(cuenta(4000), hay, hay)  # 4,000 of coins and 0.80 %
    prueba(cuenta(4100, tabla=(D("1.1"), D("0.5"))), hay, hay)
    c = cuenta(4100)
    assert c.abre_pareja(T0, "XBT", FF["XBT"], D(40), hay, hay)
    assert usd(c) == 4100 - 4000 - 32 - 2 and not c.libre("XBT")


def test_the_fee_of_spot_is_that_of_what_was_traded_in_the_thirty_days_before():
    """Without the order itself. What is converted does not count: the exchange does it."""
    c = cuenta(10**6)
    hay = exacto(100)
    tanto = []
    for moneda, q, pasan in [("XBT", 24, 0), ("ETH", 10, 1), ("XBT", 75, 2), ("ETH", 1, 29)]:
        while c.hora < T0 + pasan * 24 * HORA:
            c.acaba_la_hora()
        c.parejas.clear()
        c.futuros.clear()
        for b in c.bolsas.values():
            b.monedas = dict.fromkeys(MONEDAS, D(0))
        precio = exacto(10) if moneda == "ETH" else hay
        assert c.abre_pareja(c.hora, moneda, FF[moneda], D(q), precio, precio)
        tanto.append(c.libro[-1]["tanto"])
    assert tanto == ["0.0080", "0.0080", "0.0060", "0.0038"]  # 2,500 and 10,000, just reached
    assert c._comision_contado(T0 + 30 * 24 * HORA - MINUTO) == D("0.0038")
    assert c._comision_contado(T0 + 30 * 24 * HORA) == D("0.0060")  # the first one is out


def test_what_it_is_worth_walks_the_two_books_and_the_guarantee_uses_the_index():
    c = con_pareja("XBT", 40)
    antes = usd(c)
    c.sabe("otra", {FF["XBT"]: D(110)}, {"XBT": D(120)})
    compran = libro([(105, 30), (104, 30)], [(106, 1)])
    venden = libro([(106, 1)], [(107, 10), (200, 90)])  # no limit: it is not an order
    v = c.valora(T0, {FF["XBT"]: D(110)}, {"XBT": D(120)}, {"XBT": compran},
                 {FF["XBT"]: venden}, en_punto=True)  # fmt: skip
    monedas = (30 * 105 + 10 * 104) * D("0.994")  # 4,000 dollars traded: 0.60 %
    futuro = 40 * 100 - (10 * 107 + 30 * 200) * D("1.0005")
    assert v.valor == fija(antes + monedas + futuro) == fija(c.bolsas["alta"].valor)
    assert v.garantia == fija(antes + 40 * (100 - 110) + D("0.99") * 40 * 120)
    assert v.mantener == 40 * 110 * D("0.05")


def test_what_is_sold_whole_leaves_nothing_whatever_its_digits():
    """After a conversion the coins have all the digits there are, and a sum of parts could lose
    the last one: with a rest of 1E-47 there would never be another pair."""
    hay = [D(379) / 7, D(43) / 997, D(2618) / 997]
    tiene = D(3504) / 7
    resto = tiene - hay[0] - hay[1] - hay[2]
    assert sum([*hay, resto]) != tiene, "the digits that are lost, or this would prove nothing"
    c = cuenta(monedas={"XBT": tiene})
    c.parejas["XBT"] = Pareja(FF["XBT"])
    compras = [*zip((100, "99.9", "99.8"), hay, strict=True), ("99.7", 10**9)]
    c.vende_monedas(T0 + MINUTO, "XBT", libro(compras, [(101, 1)]))
    assert c.monedas("XBT") == 0 and c.libre("XBT") and c.vacia and not c.parejas


def test_it_is_not_worth_anything_if_something_of_it_was_not_seen():
    c = con_pareja("XBT", 40, perpetuos=[("PF_XUSD", 1, 100)])
    hay, marcas = exacto(100), {"PF_XUSD": D(100), FF["XBT"]: D(100)}
    todo = (marcas, {"XBT": D(100)}, {"XBT": hay}, {FF["XBT"]: hay})
    c.valora(T0, *todo, en_punto=False)
    assert c.bolsas["centro"].valor == 10000  # that of 08:20 is not the capital of an hour
    v = c.valora(T0, *todo, en_punto=True)
    bueno = c.bolsas["centro"].valor
    assert v.valor and v.garantia and bueno < 10000
    corto = libro([(100, 39)], [(100, 39)])
    for cambia, valor, garantia in [
        ((0, {"PF_XUSD": D(100)}), True, False), ((0, {FF["XBT"]: D(100)}), False, False),
        ((1, {}), True, False), ((2, {"XBT": None}), False, True),
        ((2, {"XBT": corto}), False, True),
        ((3, {}), False, True), ((3, {FF["XBT"]: corto}), False, True),
    ]:  # fmt: skip
        menos = list(todo)
        menos[cambia[0]] = cambia[1]
        v = c.valora(T0, *menos, en_punto=True)
        assert ((v.valor is not None), (v.garantia is not None)) == (valor, garantia), cambia
        assert c.bolsas["centro"].valor == bueno


def test_the_guarantee_of_one_coin_is_that_of_its_bigger_side():
    c = con_pareja("XBT", 40, perpetuos=[("PF_XBTUSD", 10, 100), ("PF_XUSD", -3, 100)])
    assert c.exigen(para_abrir=True) == (4000 + 300) * D("0.1")
    c.sabe("otra", {"PF_XBTUSD": D(500)}, {})
    assert c.exigen(para_abrir=True) == (5000 + 300) * D("0.1")
    assert c.exigen(para_abrir=False) == (5000 + 300) * D("0.05")
    c.futuros["PF_XBTUSD"].piezas = {"A": D(-10)}  # the two to the same side: one and the other
    assert c.exigen(para_abrir=True) == (5000 + 4000 + 300) * D("0.1")


def test_the_margin_is_that_of_the_step_that_is_reached_and_without_a_table_half():
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100), ("PF_SINUSD", 1, 100)], tabla=(D(0), D(0)))
    c.niveles = {"PF_XUSD": ((D(0), D("0.1"), D("0.05")), (D(1000), D("0.2"), D("0.1")))}
    assert c.exigen(para_abrir=True) == 200 + 50
    assert c.exigen(para_abrir=False) == 100 + 25
    c.sabe("otra", {"PF_XUSD": D("99.9")}, {})
    assert c.exigen(para_abrir=True) == D("99.9") + 50


def test_what_adds_needs_a_guarantee_and_what_reduces_does_not():
    c = cuenta(100, perpetuos=[("PF_XUSD", 9, 100)])
    assert opera(c, "PF_XUSD", 2, 100) == 0  # 1,100 ask for 110
    assert opera(c, "PF_XUSD", "0.99", 100) == D("0.99")
    c.sabe("peor", {"PF_XUSD": D(91)}, {})
    assert opera(c, "PF_XUSD", -20, 91) == 0  # it would cross to the other side
    assert opera(c, "PF_XUSD", "-0.5", 91) == D("-0.5")
    assert c._garantia(c.bolsas["centro"]) < c.exigen(para_abrir=True)
    assert len(c.operaciones) == 2


def test_one_that_is_retired_pays_ten_per_cent_of_what_each_piece_had():
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100)])
    opera(c, "PF_XUSD", -4, 100, pieza="C")
    antes = usd(c)
    c.empieza_la_hora({"PF_XUSD": D("0.1")})
    c.sabe("la ultima", {"PF_XUSD": D(80)}, {})
    c.retira(T0 + 30 * MINUTO, "PF_XUSD")
    assert usd(c) == antes - D("0.3") - 6 * 20 - D("0.1") * 14 * 80
    assert c.vacia and len(c.operaciones) == 1  # it is not an execution: it does not enter in S


def test_coins_that_could_not_be_sold_are_given_up_at_the_index():
    c = cuenta(0, monedas={"XBT": 3})
    c.retira_monedas(T0, "XBT")
    assert usd(c) == 270 and c.vacia


def test_each_event_has_its_hour_and_they_come_in_order():
    c = cuenta(perpetuos=[("PF_XUSD", 10, 100)])
    opera(c, "PF_XUSD", 1, 100, t=T0 + 30 * MINUTO)
    for t in (T0 + 29 * MINUTO, T0 + HORA):
        with pytest.raises(ValueError, match="no es su hora"):
            opera(c, "PF_XUSD", 1, 100, t=t)


def test_the_capital_is_that_of_each_hour_by_its_time():
    """With a fixed one, capital by time, also with the fractions of the ends (SB10)."""
    c = cuenta()
    for _ in range(36):
        c.acaba_la_hora()
    assert c.k(T0 + 36 * HORA) == fija(10000 * D(36) / 8760)
    assert c.k(T0 + 36 * HORA + 15 * MINUTO) == fija(10000 * D("36.25") / 8760)


def test_what_it_writes_says_what_every_execution_had_in_front():
    """§12.9.5: when the book was asked for and when it came, what was due before and after it was
    rounded, what was done, the middle, what was paid, the fee and what the study charges."""
    c = cuenta()
    c.sabe("la toma", {"PF_XUSD": D(100)}, {})
    b = Libro(((D(99), D(50)),), ((D(101), D(3)),), T0 + MINUTO, T0 + 2 * MINUTO)
    c.opera(T0 + 3 * MINUTO, "C", "PF_XUSD", Oferta(b), D(4), LUNES, D("4.7"))
    x = c.libro[-1]
    assert json.loads(json.dumps(x)) == x
    assert x["bolsas"]["centro"] == [str(usd(c)), "0", "0"]
    assert {k: x[k] for k in ("t", "que", "toma", "pieza", "contrato", "tocaba", "decidido", "pide",
                              "hace", "pedido", "recibido", "medio", "dinero")} == {
        "t": to_rfc3339(T0 + 3 * MINUTO), "que": "orden", "toma": "la toma", "pieza": "C",
        "contrato": "PF_XUSD", "tocaba": "2027-01-18", "decidido": "4.7", "pide": "4", "hace": "3",
        "pedido": to_rfc3339(b.pedido), "recibido": to_rfc3339(b.recibido), "medio": "100",
        "dinero": "303",
    }  # fmt: skip
    assert D(x["comision"]) == 303 * D("0.0005")
    assert D(x["coste"]["estudio"]["centro"]) == 300 * D("0.0010")


def test_the_delay_is_known_when_the_opening_of_each_day_is():
    c = cuenta()
    c.sabe("una", {"PF_XUSD": D(100)}, {})
    opera(c, "PF_XUSD", 10, 100)
    opera(c, "PF_XUSD", -4, 103)
    assert c.demora({}) is None
    assert c.demora({("PF_XUSD", LUNES): D(99)}) == fija(D(10 * 1 - 4 * 4))


# The quotient of two figures that are not known exactly.


@pytest.mark.parametrize(("arriba", "abajo", "sale"), [
    ((2, 1, 3), (4, 2, 5), ("0.5", "0.2", "1.5")),
    ((-2, -3, -1), (4, 2, 5), ("-0.5", "-1.5", "-0.2")),
    ((0, -3, 3), (4, 2, 5), ("0", "-1.5", "1.5")),
    ((1, 1, 1), (4, 0, 5), None),
    ((1, 1, 1), (-1, 1, 5), None),
])  # fmt: skip
def test_a_quotient_is_between_its_worst_and_its_best_ends(arriba, abajo, sale):
    a, b = (Entre(*map(D, x)) for x in (arriba, abajo))
    assert a.por(b) == (None if sale is None else Entre(*map(D, sale)))
    if sale:
        for x in (a.menor, a.centro, a.mayor):
            for y in (b.menor, b.centro, b.mayor):
                assert a.por(b).menor <= x / y <= a.por(b).mayor


def test_the_least_and_the_most_are_those_of_the_two_outside():
    assert entre({"centro": D(2), "baja": D(3), "alta": D(1)}) == Entre(D(2), D(1), D(3))
    assert entre({"centro": D(2)}) == fija(D(2))
    assert Entre(D(5), D(4), D(7)) - Entre(D(1), D(0), D(3)) == Entre(D(4), D(1), D(7))


# What is not known of a delivery (SB8c). First, the traces of the reviewer.


def entrega(centro, medio_ancho, **mas):
    c, a = D(str(centro)), D(str(medio_ancho))
    return Entrega(c, c - a, c + a, **{"cubierta": True} | mas)


def con_bolsas(c, moneda, **cuantas):
    """As if an expiry had left each purse with its own."""
    for bolsa, (dolares, monedas) in cuantas.items():
        c.bolsas[bolsa].usd = D(str(dolares))
        c.bolsas[bolsa].monedas[moneda] = D(str(monedas))
    return c


def test_somb_06_an_order_that_just_fits_after_two_deliveries_is_in_doubt():
    """±100 and ±600 dollars of two deliveries. An order that the centre can do and another
    possible account cannot."""
    c = cuenta(10000, monedas={"XBT": 50, "ETH": 300}, perpetuos=[("PF_XUSD", 1, 100)])
    for moneda, q, duda in (("XBT", 50, 2), ("ETH", 300, 2)):
        c._negocia(T0, "P", FF[moneda], D(-q), q * c.indices[moneda], c.indices[moneda])
        c.parejas[moneda] = Pareja(FF[moneda])
        c.vence(T0, moneda, entrega(c.indices[moneda], duda))
    assert c.acotan and not c.dudas
    baja, centro, alta = (c._garantia(c.bolsas[x]) for x in ("baja", "centro", "alta"))
    assert centro - baja == casi(100 * D("1.0005") + 600 * D("1.0005"))
    justo = (centro / D("0.1") - 100) / 100  # to open, 10 %; the fee is left out of this account
    assert opera(c, "PF_XUSD", justo * D("0.99"), 100) != 0
    assert not c.acotan and "garantía" in c.dudas[0][1]
    assert alta > centro


def test_an_order_that_all_of_them_can_do_or_none_can_is_not_in_doubt():
    for q, hecho in (("1", 1), ("20000", 0)):
        c = con_bolsas(cuenta(perpetuos=[("PF_XUSD", 1, 100)]), "XBT",
                       centro=(100, 1), baja=(90, 1), alta=(110, 1))  # fmt: skip
        assert opera(c, "PF_XUSD", q, 100) == hecho
        assert c.acotan


def test_somb_07_what_it_is_worth_is_inside_with_the_index_far_from_the_book():
    """Index at 100 and book at 200: who converts a coin for 100 loses one that is worth 200."""
    figuras = []
    for e in (entrega(140, 10), entrega(131, 0), entrega(150, 0), entrega(137, 0)):
        c = con_pareja("XBT", 40, usd=5500)
        c.sabe("otra", {FF["XBT"]: D(140)}, {"XBT": D(100)})
        c.vence(T0, "XBT", e)
        v = c.valora(T0, {}, {"XBT": D(100)}, {"XBT": exacto(200)}, {}, en_punto=True)
        figuras.append((v.valor, c.entre(lambda b: b.monedas["XBT"])))
    (todo, monedas), *unas = figuras
    assert monedas.menor < monedas.centro < monedas.mayor
    for valor, _ in unas:
        assert todo.menor <= valor.centro <= todo.mayor


def test_somb_08_nobody_sells_coins_that_it_does_not_have():
    c = cuenta(monedas={"XBT": 100})
    c.parejas["XBT"] = Pareja(FF["XBT"])
    c.parejas["XBT"].entrega = entrega(100, 2)
    con_bolsas(c, "XBT", centro=(0, 100), baja=(0, 97), alta=(50, 100))
    c.vende_monedas(T0, "XBT", exacto(99))
    assert c.acotan and c.vacia and c.libre("XBT")
    assert c.libro[-1]["cambia"] == {"centro": "-100", "baja": "-97", "alta": "-100"}
    # 97 or 100 coins, settled between 98 and 102, and sold at 99.
    assert c.demora({}) == Entre(D(100 * 1), D(-100), D(300))
    contado = c.operaciones[-1].coste
    assert (contado.a_medio.menor, contado.a_medio.mayor) == (97 * 99, 100 * 99)


def deja(c, libro_, q=10, **bolsas):
    """Leave the coins in ten, and sell that many of the next future."""
    c.parejas["XBT"] = Pareja(FF["XBT"])
    c.parejas["XBT"].entrega = entrega(100, 1)
    con_bolsas(c, "XBT", **bolsas)
    return c.encadena(T0, "XBT", SIGUIENTE["XBT"], D(q), libro_, exacto(100))


def ancho(compran, venden):
    return libro([(100, compran)], [(100, venden)])


@pytest.mark.parametrize(
    ("compran", "venden", "baja", "centro", "alta", "hecho", "duda"),
    [
        # Of three that have 0, 2 and 20, and a book with one at each side: in the middle there is
        # one that has 9.5 and would have been told yes.
        (1, 1, 0, 2, 20, False, True),
        (100, 100, 0, 2, 20, True, False),
        (100, 9, 0, 2, 20, True, True),  # the lowest could not buy its ten
        (9, 100, 0, 2, 20, True, True),  # the highest could not sell its ten
        # To the same side: with the biggest of the two, all; without the smallest, none.
        (1, 8, 2, 4, 5, True, False),
        (1, 7, 2, 4, 5, True, True),
        (1, 5, 2, 4, 5, False, True),
        (1, 4, 2, 4, 5, False, False),
        (8, 1, 12, 15, 18, True, False),
        (1, 1, 12, 15, 18, False, False),
        # What is due is exactly at one end: one order is of nothing, and they are not crossed.
        (1, 8, 2, 5, 10, True, False),
        (1, 1, 2, 9, 10, True, True),
        (5, 1, 10, 11, 15, True, False),
    ],
)
def test_somb_09_to_leave_the_coins_in_a_quantity(compran, venden, baja, centro, alta, hecho, duda):
    c = cuenta()
    sale = deja(c, ancho(compran, venden),
                baja=(5000, baja), centro=(5000, centro), alta=(5000, alta))  # fmt: skip
    assert (sale, not c.acotan) == (hecho, duda)
    assert c.bolsas["centro"].monedas["XBT"] == (10 if hecho else centro)
    assert c.futuros.keys() == ({SIGUIENTE["XBT"]} if hecho else set())


def test_somb_09_without_dollars_for_the_lowest_one():
    """One has to buy and has no dollars. If they cross it is always in doubt, also if the three
    are told no: one in the middle would have been told yes."""
    hay = ancho(1000, 1000)
    for usd_baja, alta, duda in ((100, 12, True), (2000, 12, False), (100, 9, True)):
        c = cuenta()
        assert deja(c, hay, baja=(usd_baja, 0), centro=(2000, 8), alta=(2000, alta))
        assert c.acotan != duda
    c = cuenta()
    assert not deja(c, hay, baja=(100, 0), centro=(100, 1), alta=(100, 2))
    assert c.acotan  # all to the same side, and not even the highest one can
    c = cuenta()
    assert not deja(c, hay, baja=(100, 0), centro=(100, 1), alta=(100, 12))
    assert not c.acotan


def test_somb_09_the_fee_of_spot_has_to_be_the_same_for_all():
    """An adjustment in which one buys and another one sells could have been of nothing."""
    c = cuenta(10**6)
    assert deja(c, ancho(1000, 1000), baja=(5000, 0), centro=(5000, 9), alta=(5000, 20))
    pagado = c.operaciones[0].coste.pagado
    assert (pagado.menor, pagado.centro, pagado.mayor) == (0, 100, 1000)
    assert c._comision_contado(T0) == D("0.0080") and c.acotan
    for _ in range(2):  # with two more, some would be at the next level and others not
        c._del_contado(T0, Coste.entre(
            {x: Coste.de(D(q), D(q * 100), D(100), D(0), D(0))
             for x, q in (("centro", 1), ("baja", 0), ("alta", 9))}, cruzan=False))  # fmt: skip
    c.valora(T0, {SIGUIENTE["XBT"]: D(100)}, {"XBT": D(100)}, {"XBT": exacto(100)},
             {SIGUIENTE["XBT"]: exacto(100)}, en_punto=True)  # fmt: skip
    assert not c.acotan and "comisión" in c.dudas[0][1]


def test_who_sells_no_coins_does_not_ask_for_their_fee():
    """That not all of them would pay the same is a doubt only if something is paid."""
    c = con_bolsas(cuenta(10**6), "XBT", centro=(0, 5), baja=(0, 5), alta=(0, 5))
    c.parejas["XBT"] = Pareja(FF["XBT"])
    c._del_contado(T0, Coste.entre(
        {x: Coste.de(D(q), D(q * 100), D(100), D(0), D(0))
         for x, q in (("centro", 1), ("baja", 0), ("alta", 99))}, cruzan=False))  # fmt: skip
    antes = len(c.libro)
    c.vende_monedas(T0, "XBT", libro([(100, 0)], [(100, 1)]))
    assert c.acotan and len(c.libro) == antes and "XBT" in c.parejas
    c.vende_monedas(T0, "XBT", exacto(100))
    assert not c.acotan and [x["que"] for x in c.libro[antes:]] == ["duda", "vende"]


def test_a_delivery_without_its_minutes_has_no_bound():
    c = con_pareja("XBT", 40)
    c.vence(T0, "XBT", entrega(100, 0, cubierta=False))
    assert not c.acotan and "no tiene cota" in c.dudas[0][1]
    c = con_pareja("XBT", 40)
    c.vence(T0, "XBT", Entrega(D(90), D(90), D(90), cubierta=True, oficial=True))
    assert c.acotan and c.entre(lambda b: b.usd) == fija(usd(c))


def test_if_the_lowest_one_runs_out_of_coins_what_is_converted_has_no_bound():
    c = con_pareja("XBT", 40, usd=4100)
    c.vence(T0, "XBT", entrega(199, 3))
    assert c.bolsas["baja"].usd < 0 < c.bolsas["alta"].usd + c.bolsas["alta"].monedas["XBT"]
    assert c.sin_cota and c.acotan


def test_what_is_seen_of_the_centre_does_not_depend_on_the_two_outside():
    """A book that holds the coins of some and not those of others, or an index that only some of
    them need: the centre is valued as if it was alone, and the bounds are over."""
    for libro_, indices, valor in (
        (libro([(100, 40)], [(101, 1)]), {"XBT": D(100)}, True),
        (libro([(100, 39)], [(101, 1)]), {"XBT": D(100)}, False),
        (libro([(100, 37)], [(101, 1)]), {"XBT": D(100)}, None),
        (None, {"XBT": D(100)}, None),
    ):
        c = con_pareja("XBT", 40, usd=20000)
        c.vence(T0, "XBT", entrega(100, 1))
        con_bolsas(c, "XBT", centro=(20000, 40), baja=(20000, 38), alta=(20000, 41))
        v = c.valora(T0, {}, indices, {"XBT": libro_}, {}, en_punto=True)
        assert (v.valor is not None) is bool(valor) and v.garantia is not None
        assert c.acotan is (valor is None)
        assert c.bolsas["centro"].valor == (20000 + 4000 * D("0.994") if valor else 20000)
    c = con_pareja("XBT", 40, usd=20000)
    c.vence(T0, "XBT", entrega(100, 1))
    con_bolsas(c, "XBT", centro=(20000, 0), baja=(20000, 0), alta=(20000, 1))
    assert c.acotan
    v = c.valora(T0, {}, {}, {"XBT": exacto(100)}, {}, en_punto=True)
    assert v.garantia == fija(D(20000)) and not c.acotan and "índice" in c.dudas[0][1]


def test_another_pair_with_coins_of_the_last_one_left_outside_is_in_doubt():
    """What the centre decides does not look at the purses of outside: for it there are none."""
    c = con_pareja("XBT", 40, usd=20000)
    c.vence(T0, "XBT", entrega(100, 1))
    con_bolsas(c, "XBT", centro=(20000, 40), baja=(20000, 40), alta=(20000, 41))
    c.vende_monedas(T0, "XBT", libro([(100, 40)], [(101, 1)]))
    assert c.libre("XBT") and c.sin_cubrir == ["XBT"] and c.acotan
    assert c.abre_pareja(T0, "XBT", SIGUIENTE["XBT"], D(10), exacto(100), exacto(100))
    assert not c.acotan and c.sin_cubrir == []


def test_a_doubt_is_written_before_what_causes_it():
    """With the three as they were: then it happens to that of the centre, by itself."""
    c = cuenta()
    assert c.abre_pareja(T0, "XBT", FF["XBT"], D(40), exacto(100), exacto(100))
    antes = str(c.bolsas["centro"].usd)
    c.vence(T0, "XBT", entrega(100, 0, cubierta=False))
    duda, vence = c.libro[-2:]
    assert (duda["que"], vence["que"]) == ("duda", "vence") and duda["t"] == vence["t"]
    assert set(duda["bolsas"]) == set(vence["bolsas"]) == {"centro"}
    assert duda["bolsas"]["centro"][0] == antes != vence["bolsas"]["centro"][0]
