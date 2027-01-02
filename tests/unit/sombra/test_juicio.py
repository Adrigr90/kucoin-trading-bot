"""What could be seen, when it stops and what it says at the end (``02`` §12.9.8). SB9 and SB10.

The worlds of the second half are whole: everything is well in them, and the result is «viable».
Each test takes something away, and it must not be «viable» any more in what depends on it."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from kbot.sombra import juicio
from kbot.sombra.cuenta import CERO, Coste, Entre, Operacion, fija
from kbot.sombra.juicio import (
    DE_LA_CARTERA,
    DE_LA_PAREJA,
    DESCARTADA,
    DUDOSA,
    NO_VIABLE,
    PIEZAS,
    REVISIONES,
    SEGURA,
    SIN_CONCLUSION,
    VIABLE,
    Juicio,
    Visto,
    llega,
)
from kbot.sombra.sigue import FINAL, Declarado, a_las
from tests.unit.sombra.apoyo import DIA, HORA, utc
from tests.unit.sombra.marcha import DICIEMBRE, SEPTIEMBRE, Marcha, libro_de

D = Decimal
T = utc(2027, 3, 29)


def tres(centro, menor, mayor):
    return Entre(D(str(centro)), D(str(menor)), D(str(mayor)))


# What a quarter has to have seen.


@pytest.mark.parametrize(
    ("que", "justo", "poco"),
    [
        ("valor", "0.98", "0.9799"), ("garantia", "0.98", "0.9799"),
        ("financiacion", "0.98", "0.9799"), ("decision", "0.95", "0.9499"),
        ("ejecucion A", "0.95", "0.9499"), ("ejecucion C", "0.95", "0.9499"),
        ("ejecucion P", "0.95", "0.9499"), ("vencimiento", "1", "0.9999"),
    ],
)  # fmt: skip
def test_the_least_that_has_to_be_seen_of_each_thing(que, justo, poco):
    assert llega(que, Visto(D(1), D(justo))) and not llega(que, Visto(D(1), D(poco)))
    assert llega(que, Visto()), "if there was nothing to see, nothing is missing"


def test_never_more_than_a_day_in_a_row_without_the_value():
    for que in ("valor", "garantia"):
        assert llega(que, Visto(D(2000), D(1976), 24)) and not llega(
            que, Visto(D(2000), D(1975), 25)
        )
    assert llega("financiacion", Visto(D(2000), D(1975), 25))


def test_the_time_in_a_row_does_not_end_with_the_quarter():
    j, antes, despues = Juicio(), REVISIONES[0] - DIA, REVISIONES[0]
    for dia in (antes, despues):
        for _ in range(13):
            j.ve("cartera", "valor", dia, D(1), se_ve=False)
    assert [x["valor"].racha for x in j.vistos["cartera"]] == [13, 26, 0]
    j.nada_que_ver("cartera", "valor")
    j.ve("cartera", "valor", despues, D(1), se_ve=False)
    assert j.vistos["cartera"][1]["valor"].racha == 26 and j._seguidas["cartera", "valor"] == 1


def test_the_day_of_a_review_is_of_the_next_quarter():
    assert [juicio.trimestre(x) for x in (REVISIONES[0] - DIA, REVISIONES[0])] == [0, 1]
    assert [juicio.trimestre(x) for x in (REVISIONES[1] - DIA, REVISIONES[1])] == [1, 2]
    # What is closed in the last days is of the last one.
    assert juicio.trimestre(REVISIONES[2] + 4 * DIA) == 2


# The stops, each one at its limit, just below and just above, and with the two purses of outside
# at one side, at the other one and one at each.

UN_POCO = D("1e-20")


@pytest.mark.parametrize(
    ("valor", "mayor", "pasa", "como"),
    [
        (tres(9000, 9000, 9000), tres(10000, 10000, 10000), True, SEGURA),
        (fija(9000 + UN_POCO), tres(10000, 10000, 10000), False, DESCARTADA),
        # With any deliveries: the highest value against the lowest of the highest ones.
        (tres(8000, 7000, 9000), tres(10100, 10000, 10200), True, SEGURA),
        (tres(8000, 7000, 9000 + UN_POCO), tres(10100, 10000, 10200), True, DUDOSA),
        (tres(9500, 9180 + UN_POCO, 9600), tres(10100, 10000, 10200), False, DESCARTADA),
        (tres(9500, 9180, 9600), tres(10100, 10000, 10200), False, DUDOSA),
    ],
)
def test_the_first_one_is_a_tenth_below_the_highest_value(valor, mayor, pasa, como):
    m = juicio.por_valor(T, valor, mayor, acotan=True)
    assert (m.parada, m.pasa, m.como, m.piezas) == (1, pasa, como, PIEZAS)
    assert juicio.por_valor(T, valor, mayor, acotan=False).como == DUDOSA


@pytest.mark.parametrize(
    ("garantia", "pasa", "como"),
    [
        (fija(D(100)), False, DESCARTADA),
        (fija(100 - UN_POCO), True, SEGURA),
        (tres(150, 100, 200), False, DESCARTADA),
        (tres(150, 100 - UN_POCO, 200), False, DUDOSA),
        (tres(90, 80, 100 - UN_POCO), True, SEGURA),
        (tres(90, 80, 100), True, DUDOSA),
    ],
)
def test_the_second_one_is_what_has_to_be_maintained(garantia, pasa, como):
    for testigo, piezas in ((False, PIEZAS), (True, ("P",))):
        m = juicio.por_garantia(T, garantia, D(100), testigo=testigo, acotan=True)
        assert (m.parada, m.pasa, m.como, m.piezas) == (2, pasa, como, piezas)
        assert ("testigo" in m.que) is testigo
    assert juicio.por_garantia(T, garantia, D(100), testigo=False, acotan=False).como == DUDOSA


def test_the_third_one_is_what_is_done_of_what_was_decided():
    for hecho, pasa, como in ((D(95), False, DESCARTADA), (95 - UN_POCO, True, SEGURA)):
        m = juicio.por_lo_hecho(T, "C", D(100), hecho, acotan=True)
        assert (m.parada, m.pasa, m.como, m.piezas) == (3, pasa, como, ("C",))
        assert juicio.por_lo_hecho(T, "C", D(100), hecho, acotan=False).como == DUDOSA
    assert juicio.por_lo_hecho(T, "A", CERO, CERO, acotan=True) is None


def operacion(mercado, dinero, cuesta):
    """Half of it is the distance, and the other half the fee."""
    medio = Entre(*(x / 2 for x in (cuesta.centro, cuesta.menor, cuesta.mayor)))
    return Operacion(T, "P", mercado, Coste(dinero, dinero, medio, medio, fija(CERO)))


@pytest.mark.parametrize(
    ("mercado", "limite", "piezas"),
    [("perpetuo", "0.002", ("A", "C")), ("futuro", "0.002", ("P",)), ("contado", "0.009", ("P",))],
)
def test_the_fourth_one_is_what_each_side_costs(mercado, limite, piezas):
    """By its money: a dear one that is small weighs little."""
    justo = [
        operacion(mercado, fija(D(900)), fija(900 * D(limite) * D("0.9"))),
        operacion(mercado, fija(D(100)), fija(100 * D(limite) * D("1.9"))),
        operacion("otro", fija(D(1)), fija(D(1))),
    ]
    m = juicio.por_coste(T, mercado, justo, acotan=True)
    assert (m.parada, m.pasa, m.como, m.piezas) == (4, False, DESCARTADA, piezas)
    de_mas = [*justo, operacion(mercado, fija(D(1)), fija(D(limite) + UN_POCO))]
    m = juicio.por_coste(T, mercado, de_mas, acotan=True)
    assert (m.pasa, m.como) == (True, SEGURA)
    assert juicio.por_coste(T, mercado, de_mas, acotan=False).como == DUDOSA
    assert juicio.por_coste(T, mercado, [], acotan=True) is None


def test_what_a_side_costs_has_bounds_in_what_divides_it_too():
    """Nine dollars of a thousand are the limit: with 999 of money they are more than that."""
    for menor, mayor, como in (
        (1000, 1000, DESCARTADA), (999, 1001, DUDOSA), (1000, 1001, DESCARTADA), (0, 1000, DUDOSA),
    ):  # fmt: skip
        suya = operacion("contado", tres(1000, menor, mayor), fija(D(9)))
        assert juicio.por_coste(T, "contado", [suya], acotan=True).como == como
    # It costs more than the limit with any of them.
    suya = operacion("contado", tres(1000, 900, 1100), tres(10, "9.91", 11))
    assert juicio.por_coste(T, "contado", [suya], acotan=True).como == SEGURA
    suya = operacion("contado", tres(1000, 900, 1100), tres(10, "9.9", 11))
    m = juicio.por_coste(T, "contado", [suya], acotan=True)
    assert (m.pasa, m.como) == (True, DUDOSA)
    # Without money in the centre, the centre has cost nothing.
    nada = operacion("contado", tres(0, 0, 1), tres(0, 0, 1))
    assert not juicio.por_coste(T, "contado", [nada], acotan=True).pasa


@pytest.mark.parametrize(
    ("gasto", "capital", "pasa", "como"),
    [
        (fija(D(21)), fija(D(1000)), False, DESCARTADA),
        (fija(21 + UN_POCO), fija(D(1000)), True, SEGURA),
        (tres(20, 19, 21), tres(1000, 1000, 1100), False, DESCARTADA),
        (tres(20, 19, 21), tres(1000, 999, 1100), False, DUDOSA),
        (tres(30, "23.2", 40), tres(1050, 1000, 1100), True, SEGURA),
        (tres(30, "23.1", 40), tres(1050, 1000, 1100), True, DUDOSA),
        (tres(-5, -9, -1), tres(1000, 900, 1100), False, DESCARTADA),
        # What divides may be nothing.
        (tres(-5, -9, -1), tres(1000, 0, 1100), False, DUDOSA),
        (tres(50, 40, 60), tres(1000, 0, 1100), True, DUDOSA),
        (tres(50, 40, 60), tres(0, -5, 5), False, DUDOSA),
    ],
)
def test_the_fifth_one_is_2_1_points_a_year(gasto, capital, pasa, como):
    m = juicio.por_exceso(T, gasto, capital, acotan=True)
    assert (m.parada, m.pasa, m.como, m.piezas) == (5, pasa, como, PIEZAS)
    assert juicio.por_exceso(T, gasto, capital, acotan=False).como == DUDOSA


def test_the_sixth_one_is_written_by_hand():
    m = juicio.por_kraken(T, "ya no los ofrece en Europa")
    assert (m.parada, m.pasa, m.como, m.piezas) == (6, True, SEGURA, PIEZAS)


# What it says at the end.


def lleno():
    """Everything was seen, and it ends."""
    j = Juicio()
    for r in REVISIONES:
        for cuenta, cosas in (("cartera", DE_LA_CARTERA), ("testigo", DE_LA_PAREJA)):
            for que in cosas:
                j.ve(cuenta, que, r - DIA, D(1), se_ve=True)
    j.vueltas |= {"cartera": 1, "testigo": 3}
    return j


BIEN = juicio.por_exceso(T, fija(D(1)), fija(D(1000)), acotan=True)
TODAS = dict.fromkeys(PIEZAS, True)


def dice(j, ha_operado=TODAS, con_demora=BIEN):
    return {p: x.dice for p, x in juicio.concluye(j, ha_operado, con_demora).items()}


def todas(que, **menos):
    return dict.fromkeys(PIEZAS, que) | {"cartera": que} | menos


def test_with_everything_seen_and_no_stop_it_is_viable():
    assert dice(lleno()) == todas(VIABLE)


def test_of_the_premium_only_the_mechanics_if_the_portfolio_never_had_it():
    j = lleno()
    j.vueltas["cartera"] = 0
    fin = juicio.concluye(j, TODAS, BIEN)
    assert fin["P"].dice == VIABLE and fin["P"].porque == ("de la prima, solo la mecánica",)
    assert not juicio.concluye(lleno(), TODAS, BIEN)["P"].porque


@pytest.mark.parametrize("pieza", PIEZAS)
def test_a_piece_that_has_done_nothing_proves_nothing(pieza):
    suyas = dice(lleno(), TODAS | {pieza: False})
    assert suyas == todas(VIABLE, cartera=SIN_CONCLUSION) | {pieza: SIN_CONCLUSION}


@pytest.mark.parametrize("trimestre", [0, 1, 2])
@pytest.mark.parametrize("que", DE_LA_CARTERA)
def test_what_was_not_seen_in_one_quarter_is_enough(que, trimestre):
    """Of the portfolio, for the three pieces."""
    j = lleno()
    j.ve("cartera", que, REVISIONES[trimestre] - DIA, D(1), se_ve=False)
    assert dice(j) == todas(SIN_CONCLUSION)
    assert j.faltan("cartera") == [(trimestre + 1, que)] and not j.faltan("testigo")


@pytest.mark.parametrize("que", DE_LA_PAREJA)
def test_what_was_not_seen_of_the_forced_pair_is_only_of_the_premium(que):
    j = lleno()
    j.ve("testigo", que, REVISIONES[1] - DIA, D(1), se_ve=False)
    assert dice(j) == todas(VIABLE, P=SIN_CONCLUSION, cartera=SIN_CONCLUSION)


def parada(n, como, piezas=PIEZAS, pasa=True):
    return juicio.Mirada(T, n, piezas, "algo", pasa, como, None, CERO)


def test_a_stop_ends_it_and_says_of_which_pieces():
    j = lleno()
    j.mira([parada(3, SEGURA, ("C",))])
    fin = juicio.concluye(j, TODAS, BIEN)
    assert {p: x.dice for p, x in fin.items()} == todas(SIN_CONCLUSION, C=NO_VIABLE,
                                                       cartera=NO_VIABLE)  # fmt: skip
    assert fin["A"].porque == ("se paró antes, por otra pieza",)
    assert fin["C"].porque == ("parada 3, algo: segura",)


def test_a_stop_that_may_not_be_with_other_deliveries_ends_it_without_saying_so():
    j = lleno()
    j.mira([parada(1, DUDOSA)])
    assert dice(j) == todas(SIN_CONCLUSION)
    # Of several at once, a sure one is enough.
    j.mira([parada(5, SEGURA)])
    assert dice(j) == todas(NO_VIABLE)


def test_a_stop_counts_although_its_quarter_had_not_seen_enough():
    j = Juicio()
    j.ve("cartera", "valor", REVISIONES[0] - DIA, D(1), se_ve=False)
    j.mira([parada(1, SEGURA)])
    assert dice(j, con_demora=None) == todas(NO_VIABLE)


def test_a_look_that_may_have_been_a_stop_is_remembered_for_ever():
    """The first one of each kind. It goes on, and it cannot be «viable» any more."""
    j = lleno()
    j.mira([parada(2, DUDOSA, ("P",), pasa=False), parada(4, DESCARTADA, pasa=False), None])
    j.mira([parada(2, DUDOSA, ("P",), pasa=False)])
    assert len(j.dudosas) == 1 and not j.paradas
    assert dice(j) == todas(VIABLE, P=SIN_CONCLUSION, cartera=SIN_CONCLUSION)


def test_with_the_delay_it_has_to_pass_too():
    for gasto, acotan, como in ((fija(D(22)), True, SEGURA), (fija(D(1)), False, DUDOSA)):
        mala = juicio.por_exceso(T, gasto, fija(D(1000)), acotan=acotan)
        assert mala.como == como and dice(lleno(), con_demora=mala) == todas(SIN_CONCLUSION)
    assert dice(lleno(), con_demora=None) == todas(SIN_CONCLUSION)


def test_two_quarters_without_its_value_cut_it():
    j = lleno()
    for n, corta in ((0, False), (2, True)):
        j.ve("cartera", "valor", REVISIONES[n] - DIA, D(1), se_ve=False)
        assert j.sin_valor(3) is corta
    assert not j.sin_valor(2), "the one that has not ended says nothing"
    j.cortado = "así"
    assert dice(j) == todas(SIN_CONCLUSION)


# Two whole worlds: two weeks without premium, and the five from the last opening to the end.

SOL, ADA, XRP = "PF_SOLUSD", "PF_ADAUSD", "PF_XRPUSD"


def entero(raiz, arranque, prima):
    """A and C change every day and every week, and nothing moves but them."""
    g = Marcha(raiz, arranque)
    for simbolo, precio in ((SOL, 100), (ADA, "0.5"), (XRP, 2)):
        g.m.perpetuo(simbolo, precio)
    g.monedas(prima=prima, vencen=(SEPTIEMBRE, DICIEMBRE))
    for moneda, precio in (("XBT", 50000), ("ETH", 2500)):
        g.minutos(moneda, SEPTIEMBRE, precio, 5)
    g.antes()
    for n in range((FINAL - arranque).days):
        dia = arranque + n * DIA
        g.horas(dia)
        pesos = {SOL: ("0.05", "0.07")[n % 2], ADA: "0.02"}
        compra = [(ADA, XRP)[dia.isocalendar().week % 2]]
        g.diaria(dia, pesos, compra, [SOL], ka="0.5", kc="0.4")
    for s in g.m.velas:
        g.velas(s, FINAL, 1)
    g.horas(FINAL, 0, 1)
    g.m.diaria(FINAL)
    return g


@pytest.fixture(scope="module")
def dos_semanas(tmp_path_factory):
    return entero(tmp_path_factory.mktemp("corto"), date(2027, 9, 13), 1)


@pytest.fixture(scope="module")
def cinco_semanas(tmp_path_factory):
    return entero(tmp_path_factory.mktemp("largo"), date(2027, 8, 25), "1.05")


def fin_de(s):
    return {p: x.dice for p, x in s.concluye().items()}


def falta_en(s, cuenta="cartera"):
    return {que for _, que in s.juicio.faltan(cuenta)}


def test_a_whole_world_ends_well(cinco_semanas):
    s = cinco_semanas.sigue()
    assert fin_de(s) == todas(VIABLE) and not s.juicio.dudosas
    for cuenta, cosas in s.juicio.vistos.items():
        assert all(x.parte == 1 for x in cosas[2].values()), cuenta
        assert all(x.parte is None for n in (0, 1) for x in cosas[n].values())
    # 33 days of 24 hours in the portfolio; the forced pair is not there from Friday on.
    assert s.juicio.vistos["cartera"][2]["valor"].hay == 33 * 24
    assert s.juicio.vistos["testigo"][2]["valor"].hay == 30 * 24 + 8


def test_nobody_saw_the_minutes_of_the_delivery(cinco_semanas, tmp_path):
    """Neither of the two accounts has a bound any more, and nothing that needs it is passed. The
    official figures give it back."""
    g = cinco_semanas.copia(tmp_path, lambda c, de, url, x: None if "/1m?" in url else x)
    s = g.sigue()
    assert fin_de(s) == todas(SIN_CONCLUSION)
    assert falta_en(s) == falta_en(s, "testigo") == {"vencimiento"}
    assert {n for n, _ in s.juicio.dudosas} == {1, 2, 3, 4, 5}
    dicen = {"FF_XBTUSD_270924": D(50001), "FF_ETHUSD_270924": D("2500.5")}
    assert fin_de(g.sigue(declarado=Declarado(entregas=dicen))) == todas(VIABLE)


def test_of_a_world_without_premium_a_and_c_are_told(dos_semanas):
    """The forced pair has not expired: of the third one, nothing."""
    s = dos_semanas.sigue()
    assert fin_de(s) == todas(VIABLE, P=SIN_CONCLUSION, cartera=SIN_CONCLUSION)
    assert s.concluye()["P"].porque == ("no ha operado",)
    assert not falta_en(s) and not falta_en(s, "testigo")


def algunas(clase, de, cada):
    return clase == "horaria" and de.minute == 0 and de.hour % cada == 3


def sin_precio(dicho, simbolo, campo):
    for x in dicho["tickers"]:
        if x["symbol"] == simbolo:
            del x[campo]
    return dicho


def ticker_sin(simbolo, campo, cada=12):
    def cambia(clase, de, url, dicho):
        si = url.endswith("/tickers") and algunas(clase, de, cada)
        return sin_precio(dicho, simbolo, campo) if si else dicho

    return cambia


def sin_los_libros(clase, de, url, dicho):
    si = algunas(clase, de, 12) and ("/orderbook" in url or "/Depth" in url)
    return None if si else dicho


@pytest.mark.parametrize(
    ("cambia", "cartera", "testigo"),
    [
        # Two hours a day are more than two of every hundred.
        (ticker_sin(SOL, "markPrice"), {"valor", "garantia"}, set()),
        (ticker_sin(SOL, "fundingRate"), {"financiacion"}, set()),
        (ticker_sin("FF_XBTUSD_271231", "markPrice"), set(), {"garantia"}),
        (sin_los_libros, set(), {"valor"}),
    ],
    ids=["una marca", "una tasa", "la marca del trimestral", "los libros de la pareja"],
)
def test_a_toma_that_came_may_not_say_it_all(dos_semanas, tmp_path, cambia, cartera, testigo):
    """It is there, on time, with its tickers. What it does not say was not seen, and the rest is
    told as always."""
    s = dos_semanas.copia(tmp_path, cambia).sigue()
    assert falta_en(s) == cartera and falta_en(s, "testigo") == testigo
    suyas = SIN_CONCLUSION if cartera else VIABLE
    assert fin_de(s) == todas(suyas, P=SIN_CONCLUSION, cartera=SIN_CONCLUSION)
    assert (s.cartera.supuesto > 0) is ("financiacion" in cartera) or not s.cartera.tasas[SOL]


def test_a_rate_that_did_not_come_is_the_last_one_and_cannot_make_it_cheaper(dos_semanas, tmp_path):
    """At 0.003 dollars an hour each SOL, whoever is short is paid: known, it counts."""

    def con_tasa(falta):
        def cambia(clase, de, url, dicho):
            if url.endswith("/tickers"):
                for x in dicho["tickers"]:
                    x["fundingRate"] = "0.003" if x["symbol"] == SOL else 0
                if falta and algunas(clase, de, 12):
                    return sin_precio(dicho, SOL, "fundingRate")
            return dicho

        return cambia

    sabida = dos_semanas.copia(tmp_path / "a", con_tasa(False)).sigue().cartera
    supuesta = dos_semanas.copia(tmp_path / "b", con_tasa(True)).sigue().cartera
    # The same money is paid, and what the study counts is the same.
    assert sabida.bolsas["centro"].usd == supuesta.bolsas["centro"].usd
    assert sabida.financiacion < supuesta.financiacion < 0
    assert sabida.supuesto == 0 < supuesta.supuesto


def test_a_month_without_the_books_of_the_forced_pair(dos_semanas, tmp_path):
    """A and C have all of theirs, in the daily toma."""

    def cambia(clase, de, url, dicho):
        return None if clase == "horaria" and ("/orderbook" in url or "/Depth" in url) else dicho

    s = dos_semanas.copia(tmp_path, cambia).sigue()
    assert not falta_en(s) and {"ejecucion P"} <= falta_en(s, "testigo")
    assert fin_de(s)["A"] == fin_de(s)["C"] == VIABLE


@pytest.mark.parametrize(("horas", "basta"), [(24, True), (25, False)])
def test_a_day_without_any_hourly_toma(dos_semanas, tmp_path, horas, basta):
    """24 hours of two weeks are more than the two per cent: of a quarter, they are not. Here it is
    the time in a row that is looked at."""
    desde = a_las(date(2027, 9, 16), 5)
    g = dos_semanas.copia(
        tmp_path, falta=lambda c, de: c == "horaria" and desde <= de < desde + horas * HORA
    )
    visto = g.sigue().juicio.vistos["cartera"][2]["valor"]
    assert visto.racha == horas and visto.hay - visto.se_vio == horas
    assert (visto.racha <= juicio.MINIMO.horas_seguidas) is basta


def test_the_days_without_a_decision(dos_semanas, tmp_path):
    """One of fourteen is more than the five per cent. Nobody moves that day, and it is told."""
    falta = a_las(date(2027, 9, 16))
    s = dos_semanas.copia(tmp_path, falta=lambda c, de: (c, de) == ("diaria", falta)).sigue()
    assert falta_en(s) == {"decision"}
    assert not [x for x in libro_de(s.cartera, "orden") if x["t"].startswith("2027-09-16")]
    visto = s.juicio.vistos["cartera"][2]["decision"]
    assert (visto.hay, visto.se_vio) == (14, 13)


@pytest.mark.parametrize("cuales", [{SOL}, {"PF_ETHUSD"}, {"/instruments"}])
def test_a_daily_toma_without_a_candle_has_not_been_seen(dos_semanas, tmp_path, cuales):
    """Of one that is held, or of more than one of every twenty that could be opened: there are
    five. And without the contracts, of none."""
    dia = a_las(date(2027, 9, 16))

    def cambia(clase, de, url, dicho):
        quita = (clase, de) == ("diaria", dia) and any(x in url for x in cuales)
        return None if quita and "orderbook" not in url else dicho

    g = dos_semanas.copia(tmp_path, cambia)
    if "/instruments" in cuales:
        del g.dias[dia.date()]
    s = g.sigue()
    assert falta_en(s) == {"decision"}
    assert s.juicio.vistos["cartera"][2]["decision"].se_vio == 13


@pytest.mark.parametrize("pieza", ["A", "C"])
def test_without_the_books_of_what_was_decided(dos_semanas, tmp_path, pieza):
    """ADA is only of A after the first week, and XRP only of C."""
    suyo = {"A": ADA, "C": XRP}[pieza]
    arranque = a_las(dos_semanas.arranque)
    g = dos_semanas.copia(
        tmp_path,
        lambda c, de, url, x: None if f"symbol={suyo}" in url and de <= arranque + 7 * DIA else x,
    )
    s = g.sigue()
    assert f"ejecucion {pieza}" in falta_en(s) and fin_de(s)[pieza] == SIN_CONCLUSION


# A stop stops it.


def con_precios(g, raiz, precios):
    """Each contract at another price from an instant on: its mark and its book."""

    def cambia(clase, de, url, dicho):
        for simbolo, (desde, veces) in precios.items():
            if de < desde:
                continue
            if url.endswith("/tickers"):
                for x in dicho["tickers"]:
                    if x["symbol"] == simbolo:
                        x["markPrice"] = str(D(str(x["markPrice"])) * veces)
            elif f"symbol={simbolo}" in url and "orderBook" in dicho:
                for lado in dicho["orderBook"].values():
                    for tramo in lado:
                        tramo[0] = str(D(str(tramo[0])) * veces)
        return dicho

    return g.copia(raiz, cambia)


def test_the_value_stops_everything_and_for_ever(dos_semanas, tmp_path):
    """C has 500 dollars short of SOL, and A 250 or 350 long: at five times its price, more than a
    tenth of the account is gone."""
    cae = a_las(date(2027, 9, 15), 9)
    s = con_precios(dos_semanas, tmp_path, {SOL: (cae, 8)}).sigue()
    (una,) = s.juicio.paradas
    assert (una.parada, una.como) == (1, SEGURA) and una.t - cae < timedelta(minutes=1)
    assert fin_de(s) == todas(NO_VIABLE) and not s.revisiones
    assert s.cartera.ultimo == s.testigo.ultimo == una.t
    assert s.cartera.tiene("C", SOL), "nothing is sold: it is not followed any more"


def test_the_guarantee_of_the_forced_pair_only_ends_the_premium(dos_semanas, tmp_path):
    """Its future goes to nine times what it was, and the coins do not."""
    sube = a_las(date(2027, 9, 15), 9)
    g = con_precios(dos_semanas, tmp_path, {"FF_XBTUSD_271231": (sube, 9)})
    s = g.sigue()
    (una,) = s.juicio.paradas
    assert (una.parada, una.como, una.piezas) == (2, SEGURA, ("P",)) and "testigo" in una.que
    fin = s.concluye()
    assert fin["P"].dice == fin["cartera"].dice == NO_VIABLE
    assert fin["A"].dice == fin["C"].dice == SIN_CONCLUSION


def test_the_highest_value_is_only_that_of_the_hours(dos_semanas, tmp_path):
    """What the toma of 08:20 or the daily one says may stop it, and is not what it falls from."""

    def cambia(clase, de, url, dicho):
        alto = clase == "diaria" and de == a_las(date(2027, 9, 15))
        if url.endswith("/tickers") and alto:
            for x in dicho["tickers"]:
                if x["symbol"] == SOL:
                    x["markPrice"] = 1
        return dicho

    s = dos_semanas.copia(tmp_path, cambia).sigue()
    assert not s.juicio.paradas and s._mayor.centro < 10010


def test_the_sixth_one_stops_it_on_its_day(dos_semanas):
    s = dos_semanas.sigue(declarado=Declarado(sexta=(date(2027, 9, 17), "sin perpetuos")))
    (una,) = s.juicio.paradas
    assert (una.parada, una.t) == (6, a_las(date(2027, 9, 17)))
    assert fin_de(s) == todas(NO_VIABLE)


@pytest.mark.parametrize(("parte", "fin"), [("0.01", VIABLE), ("0.3", SIN_CONCLUSION)])
def test_the_delay_may_not_let_it_be_viable(dos_semanas, tmp_path, parte, fin):
    """The day in which C buys 500 dollars of XRP opened below. It stops nothing: five dollars are
    less than 2.1 points a year, and 150 are more."""
    lunes = int(a_las(dos_semanas.arranque).timestamp()) * 1000

    def cambia(clase, de, url, dicho):
        if "/trade/PF_XRPUSD" in url:
            for vela in dicho["candles"]:
                if vela["time"] == lunes:
                    vela["open"] = str(D(vela["open"]) * (1 - D(parte)))
        return dicho

    s = dos_semanas.copia(tmp_path, cambia).sigue()
    b = s.revisiones[-1].cartera
    assert not s.juicio.paradas and b.demora.centro == 500 * D(parte)
    assert fin_de(s)["A"] == fin_de(s)["C"] == fin


def test_without_the_opening_of_a_day_there_is_no_favourable_end(dos_semanas, tmp_path):
    """Kraken never gave the candle of a day in which SOL was traded: the portfolio has not ended
    badly, and it is not known what the delay cost."""
    dia = int(a_las(date(2027, 9, 21)).timestamp()) * 1000

    def cambia(clase, de, url, dicho):
        if "/trade/PF_SOLUSD" in url:
            dicho["candles"] = [x for x in dicho["candles"] if x["time"] != dia]
        return dicho

    s = dos_semanas.copia(tmp_path, cambia).sigue()
    assert s.revisiones[-1].cartera.demora is None and not s.juicio.paradas
    assert fin_de(s) == todas(SIN_CONCLUSION)


def test_the_review_of_a_quarter_is_at_midnight_with_or_without_its_toma(tmp_path):
    """What was done until then, and nothing of that day."""
    for hay in (True, False):
        g = Marcha(tmp_path / str(hay), date(2027, 3, 26))
        g.m.perpetuo(SOL, 100)
        g.antes()
        for n in range(4):
            dia = g.arranque + n * DIA
            if hay or n < 3:
                g.horas(dia, 0, 1)
            g.diaria(dia, {SOL: ("0.05", "0.07")[n % 2]})
        s = g.sigue()
        (r,) = s.revisiones
        assert (r.dia, r.cartera.hasta) == (REVISIONES[0], a_las(REVISIONES[0]))
        assert abs(r.cartera.k.centro * 8760 / 72 - 10000) < 1
        # Without that toma, nor those of the three hours before, nothing is done on that day.
        assert len(libro_de(s.cartera, "orden")) == 3 + hay and not s.acabado
        assert [m.parada for m in r.miradas] == [3, 4, 5]


def test_it_is_cut_at_the_second_quarter_without_value(tmp_path):
    """One toma a day: of the value, one of every 24 hours."""
    g = Marcha(tmp_path, date(2027, 3, 26))
    g.m.perpetuo(SOL, 100)
    g.antes()
    for dia in (date(2027, 3, 26), date(2027, 3, 29), date(2027, 6, 28), date(2027, 6, 29)):
        g.horas(dia, 0)
        g.diaria(dia, {SOL: "0.05"})
    s = g.sigue()
    assert [r.dia for r in s.revisiones] == list(REVISIONES[:2]) and s.acabado
    assert s.juicio.cortado and fin_de(s) == todas(SIN_CONCLUSION)
    assert s.cartera.ultimo < a_las(date(2027, 6, 28), 1)


def test_the_time_is_that_of_the_account(cinco_semanas):
    """SB10: with a fixed capital K is the capital by the time, with the part of the last hour and
    without counting twice what is looked at at 08:20."""
    s = cinco_semanas.sigue()
    for nombre, b in s.finales.items():
        c = s.cartera if nombre == "cartera" else s.testigo
        horas = D((b.hasta - c_desde(c)) // timedelta(microseconds=1)) / 3_600_000_000
        valores = [D(x["valor"]["centro"]) for x in libro_de(c, "valora") if x["en_punto"]]
        medio = b.k.centro * 8760 / horas
        assert min(valores) <= medio <= max(valores)


def c_desde(c):
    return datetime.fromisoformat(c.libro[0]["t"])
