"""The last days (``02`` §12.9.5 and §12.9.6, SB10b): no new pair from the 24th of September, all of
it closed on Monday the 27th, what could not be until Friday, and what is left then, retired."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import pytest

from kbot.sombra.sigue import FINAL, ULTIMO, a_las
from tests.unit.sombra.apoyo import DIA, MINUTO, libro
from tests.unit.sombra.marcha import DICIEMBRE, SEPTIEMBRE, Marcha, libro_de

D = Decimal
SOL, ADA, XRP = "PF_SOLUSD", "PF_ADAUSD", "PF_XRPUSD"
DE_SEPTIEMBRE, DE_DICIEMBRE = "FF_XBTUSD_270924", "FF_XBTUSD_271231"
LUNES_ANTES = date(2027, 9, 20)
MARTES, MIERCOLES, JUEVES, VIERNES = (FINAL + i * DIA for i in range(1, 5))


def hechos(c, *que):
    return [(x["t"][5:16], x["que"]) for x in c.libro if x["que"] in que]


def ordenes(s):
    return [(x["t"][5:16], x["pieza"], x["contrato"], D(x["hace"]))
            for x in libro_de(s.cartera, "orden")]  # fmt: skip


@pytest.fixture
def g(tmp_path):
    """The last week: A has SOL and ADA, C has XRP and SOL, and both accounts a pair of December
    in bitcoin and in ether."""
    g = Marcha(tmp_path, LUNES_ANTES)
    for simbolo, precio in ((SOL, 100), (ADA, "0.5"), (XRP, 2)):
        g.m.perpetuo(simbolo, precio)
    g.monedas(prima="1.05", vencen=(SEPTIEMBRE, DICIEMBRE))
    g.antes()
    g.horas(LUNES_ANTES, 0, 1)
    g.diaria(LUNES_ANTES, {SOL: "0.05", ADA: "0.02"}, compra=[XRP], vende=[SOL], ka="0.5", kc="0.2")
    return g


def ultimo(g, dia, *horas):
    """A day after the end: the reader decides nothing any more."""
    for s in g.m.velas:
        if s in g.m.tickers:
            g.velas(s, dia, 1)
    g.horas(dia, 0)
    g.m.diaria(dia)
    g.horas(dia, *(horas or (1,)))


def test_on_the_last_monday_everything_is_closed(g):
    """First C and then A, each one by name, in the daily toma; and the pairs at 01:00."""
    ultimo(g, FINAL)
    s = g.sigue()
    assert ordenes(s)[4:] == [
        ("09-27T00:04", "C", SOL, D("2.5")), ("09-27T00:04", "C", XRP, -125),
        ("09-27T00:04", "A", ADA, -200), ("09-27T00:04", "A", SOL, D("-2.5")),
    ]  # fmt: skip
    for c in (s.cartera, s.testigo):
        assert c.vacia and [t for t, _ in hechos(c, "cierra")] == ["09-27T01:00"] * 2
    assert s.acabado and not s.juicio.paradas
    (revision,) = s.revisiones
    assert revision.dia == FINAL
    # Up to the last closing, and not a second more.
    for c, suyo in ((s.cartera, revision.cartera), (s.testigo, revision.testigo)):
        cierre = libro_de(c, "cierra")[-1]["t"]
        assert suyo.hasta == datetime.fromisoformat(cierre) > a_las(FINAL, 1)
        assert suyo.valor.centro == c.bolsas["centro"].usd


def test_with_nothing_open_it_ends_at_midnight(tmp_path):
    g = Marcha(tmp_path, LUNES_ANTES)
    g.m.perpetuo(SOL, 100)
    g.antes()
    g.horas(FINAL, 0)
    s = g.sigue()
    assert s.acabado and s.finales["cartera"].hasta == a_las(FINAL)
    assert abs(s.finales["cartera"].k.centro - D(10000) * 7 * 24 / 8760) < D("1e-20")


def test_what_has_no_book_is_closed_in_the_first_one_that_comes(g):
    """Also what does not fit. That it was not there on its day is counted once."""
    g.m.libros[ADA] = ([], [])
    g.m.libros[XRP] = libro(2, hondo=100)
    ultimo(g, FINAL)
    ultimo(g, MARTES)
    g.m.pon(ADA, "0.4")
    ultimo(g, MIERCOLES)
    s = g.sigue()
    assert [(t[3:5], c, q) for t, _, c, q in ordenes(s)[4:]] == [
        ("27", SOL, D("2.5")), ("27", XRP, -50), ("27", SOL, D("-2.5")),
        ("28", XRP, -50), ("29", XRP, -25), ("29", ADA, -200),
    ]  # fmt: skip
    assert s.acabado and s.finales["cartera"].hasta.date() == MIERCOLES
    # Of A, the 100 dollars of ADA were not seen; C was, and 150 of 250 are not done on its day.
    vistos = s.juicio.vistos["cartera"][2]
    assert vistos["ejecucion A"].hay - vistos["ejecucion A"].se_vio == 100
    assert vistos["ejecucion C"].hay == vistos["ejecucion C"].se_vio
    assert s.juicio.dinero["C"][1:] == [1000, 850] and s.juicio.dinero["A"][1:] == [600, 600]


def test_no_candle_is_needed_to_go_out(g):
    for s in (SOL, ADA, XRP):
        g.m.velas[s] = {}
    g.horas(FINAL, 0)
    g.m.diaria(FINAL)
    assert not g.sigue().cartera.de_la_pieza("A")


def test_what_is_left_after_friday_is_retired(g):
    """At the last mark that was seen, and with a tenth of punishment."""
    g.m.libros[ADA] = ([], [])
    for dia in (FINAL, MARTES, MIERCOLES, JUEVES, VIERNES):
        ultimo(g, dia)
    s = g.sigue(a_las(ULTIMO + DIA, 3))
    (una,) = libro_de(s.cartera, "retira")
    assert una["t"] == "2027-10-02T00:00:00.000000Z" and una["contrato"] == ADA
    assert D(una["castigo"]) == 10
    assert s.acabado and s.finales["cartera"].hasta == a_las(ULTIMO + DIA)
    assert s.finales["testigo"].hasta.date() == FINAL
    assert s.revisiones[-1].dia == FINAL


def test_until_friday_it_is_waited_for(g):
    g.m.libros[ADA] = ([], [])
    for dia in (FINAL, MARTES, MIERCOLES, JUEVES):
        ultimo(g, dia)
    s = g.sigue(a_las(VIERNES, 23))
    assert not s.acabado and s.concluye() is None and not s.revisiones
    g.m.pon(ADA, "0.5")
    ultimo(g, VIERNES)
    assert g.sigue().cartera.vacia


@pytest.mark.parametrize("falta", ["XBT", DE_DICIEMBRE])
def test_a_pair_is_closed_whole_or_it_waits(g, falta):
    bueno = g.m.libros[falta]
    g.m.libros[falta] = ([], [])
    ultimo(g, FINAL, 1, 2)
    g.m.libros[falta] = bueno
    g.horas(FINAL, 3)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert hechos(c, "cierra") == [("09-27T01:00", "cierra"), ("09-27T03:00", "cierra")]
        assert [x["moneda"] for x in libro_de(c, "cierra")] == ["ETH", "XBT"]


def test_a_pair_that_is_left_after_friday_is_retired_too(g):
    """The coins and the future, each with its punishment: nobody saw at what they could be
    closed."""
    g.m.libros[DE_DICIEMBRE] = ([], [])
    for dia in (FINAL, MARTES, MIERCOLES, JUEVES, VIERNES):
        ultimo(g, dia)
    s = g.sigue(a_las(ULTIMO + DIA))
    for c in (s.cartera, s.testigo):
        assert c.vacia and [x for _, x in hechos(c, "retira", "retira_monedas")] == [
            "retira", "retira_monedas",
        ]  # fmt: skip
        visto = s.juicio.vistos[c.nombre][2]["ejecucion P"]
        q = D(libro_de(c, "abre")[0]["cantidad"])
        assert visto.hay - visto.se_vio == q * (52500 + 50000)


def test_from_the_24th_of_september_no_pair_is_opened(tmp_path):
    """Nor is it tried again: what could not be on Thursday is left."""
    g = Marcha(tmp_path, SEPTIEMBRE - DIA)
    g.monedas(prima="1.05", vencen=(SEPTIEMBRE, DICIEMBRE))
    g.antes()
    bueno = g.m.libros[DE_DICIEMBRE]
    g.m.libros[DE_DICIEMBRE] = libro(52500, hondo=100)
    g.horas(SEPTIEMBRE - DIA, 0, 1)
    g.m.libros[DE_DICIEMBRE] = bueno
    g.horas(SEPTIEMBRE, 0, 1)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert [x["moneda"] for x in libro_de(c, "abre")] == ["ETH"]
    assert s.diario[-1]["t"].date() == SEPTIEMBRE - DIA


def test_the_pairs_of_september_are_not_followed(tmp_path):
    g = Marcha(tmp_path, date(2027, 8, 23))
    g.monedas(prima="1.05", vencen=(SEPTIEMBRE, DICIEMBRE))
    g.antes()
    g.horas(date(2027, 8, 23), 0, 1)
    for moneda, precio in (("XBT", 50000), ("ETH", 2500)):
        g.minutos(moneda, SEPTIEMBRE, precio, 1)
    g.horas(SEPTIEMBRE, 0, 7, 8, 9)
    s = g.sigue()
    for c in (s.cartera, s.testigo):
        assert hechos(c, "abre", "vence", "vende", "encadena") == [
            *[("08-23T01:00", "abre")] * 2, *[("09-24T08:00", "vence")] * 2,
            *[("09-24T08:20", "vende")] * 2,
        ]  # fmt: skip
        assert c.vacia


def test_the_portfolio_may_end_before_the_forced_pair(g):
    """Each one with its own last closing; the last review waits for the two of them."""
    ultimo(g, FINAL)
    s = g.sigue(a_las(FINAL, 1) + MINUTO)
    assert s.acabado
    otra = Marcha(g.m.raiz.parent / "otra", LUNES_ANTES)
    otra.monedas(prima=1, vencen=(SEPTIEMBRE, DICIEMBRE))  # only the forced one opens it
    otra.antes()
    otra.horas(LUNES_ANTES, 0, 1)
    otra.m.libros[DE_DICIEMBRE] = ([], [])
    otra.horas(FINAL, 0, 1)
    otra.m.pon(DE_DICIEMBRE, 50000)
    otra.horas(MARTES, 5)
    s = otra.sigue(a_las(FINAL, 20))
    assert list(s.finales) == ["cartera"] and not s.revisiones and not s.acabado
    s = otra.sigue()
    assert s.acabado and s.finales["cartera"].hasta == a_las(FINAL)
    assert s.finales["testigo"].hasta.date() == MARTES
    assert s.revisiones[-1].cartera.k == s.finales["cartera"].k
