"""Who follows the tomas (``02`` §12.9.5 and §12.9.7): what is done, when, and with what. SB5, SB7,
SB8b, SB10b and SB11; what could not be seen and the stops are in ``test_juicio``."""

from __future__ import annotations

import shutil
from decimal import Decimal

import pytest

from kbot.sombra import captura
from kbot.sombra.cuenta import fija
from kbot.sombra.sigue import (
    Mercado,
    NoCuadra,
    a_las,
    al_paso,
)
from tests.unit.sombra.apoyo import DIA, MINUTO
from tests.unit.sombra.marcha import (
    ARRANQUE,
    Marcha,
    libro_de,
)

D = Decimal
LUNES = ARRANQUE
MARTES, MIERCOLES, JUEVES, VIERNES = (LUNES + i * DIA for i in range(1, 5))
SOL, ADA, XRP = "PF_SOLUSD", "PF_ADAUSD", "PF_XRPUSD"


@pytest.fixture
def g(tmp_path):
    """Three contracts, and everything that is known when it starts."""
    g = Marcha(tmp_path)
    for simbolo, precio in ((SOL, 100), (ADA, "0.5"), (XRP, 2)):
        g.m.perpetuo(simbolo, precio)
    g.antes()
    return g


def ordenes(s, pieza=None):
    return [
        (x["t"][:16], x["pieza"], x["contrato"], D(x["hace"]))
        for x in libro_de(s.cartera, "orden")
        if pieza in (None, x["pieza"])
    ]


def tiene(s, pieza):
    return {k: q for k, q in s.cartera.de_la_pieza(pieza).items()}


# The day (§12.9.2 and §12.9.5).


def test_first_c_and_then_a_each_by_name_and_at_the_last_book(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05", ADA: "0.02"}, compra=[XRP], vende=[SOL], ka="0.5", kc="0.8")
    s = g.sigue()
    assert ordenes(s) == [
        ("2027-01-18T00:04", "C", SOL, -10),  # 12.5 % x 0.8 x 10,000 / 100
        ("2027-01-18T00:04", "C", XRP, 500),
        ("2027-01-18T00:04", "A", ADA, 200),  # 0.02 x 0.5 x 10,000 / 0.5
        ("2027-01-18T00:04", "A", SOL, D("2.5")),
    ]
    filas = libro_de(s.cartera, "orden")
    assert len({x["t"] for x in filas}) == 1
    assert filas[0]["t"] == max(x["recibido"] for x in filas)


def test_a_moves_only_what_is_more_than_a_fifth_away(g):
    """What is due goes from 5 to what each weight says: the band is over what is due."""
    for peso, hace in (
        ("0.0625", 0),
        ("0.06251", D("1.251")),
        ("0.0417", 0),
        ("0.0416", -D("0.84")),
    ):
        uno = Marcha(g.m.raiz / peso)
        uno.m.perpetuo(SOL, 100)
        uno.antes()
        for dia, w in ((LUNES, "0.05"), (MARTES, peso)):
            uno.horas(dia, 0)
            uno.diaria(dia, {SOL: w})
        s = uno.sigue()
        hechas = [q for t, _, _, q in ordenes(s) if t.startswith("2027-01-19")]
        assert [round(q, 2) for q in hechas] == ([round(D(hace), 2)] if hace else []), peso


def test_what_is_not_due_any_more_is_closed_and_the_rest_stays(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05", ADA: "0.02"})
    g.horas(MARTES, 0)
    g.diaria(MARTES, {ADA: "0.02"})
    s = g.sigue()
    assert ordenes(s)[2:] == [("2027-01-19T00:04", "A", SOL, -5)]
    assert tiene(s, "A") == {ADA: 400}


def test_without_the_candle_of_yesterday_a_contract_stays_as_it_is(g):
    """Also if nothing is due of it, and also if C has to change it that day."""
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05"}, vende=[XRP])
    for i in range(4):  # the first one without a candle is that of Monday
        g.m.velas[SOL].pop(LUNES + i * DIA, None)
    g.velas(XRP, MARTES)
    g.m.velas[SOL][MARTES] = (100, 100, 1)
    g.horas(MARTES, 0)
    g.diaria(MARTES)
    s = g.sigue()
    assert tiene(s, "A") == {SOL: 5}
    assert [x["que"] for x in s.diario if x.get("contrato") == SOL][-1] == "sin vela"


def test_quantities_are_those_that_each_contract_admits():
    assert al_paso(D("1.239"), D("0.01")) == D("1.23")
    assert al_paso(D("-1.239"), D("0.01")) == D("-1.23")
    assert al_paso(D("123456"), D(1000)) == 123000
    assert al_paso(D("0.009"), D("0.01")) == 0


def test_a_step_may_be_of_a_thousand(g):
    g.m.contratos[ADA]["contractValueTradePrecision"] = -2
    g.antes()
    g.horas(LUNES, 0)
    g.diaria(LUNES, {ADA: "0.0299"})  # 598 are due
    s = g.sigue()
    assert ordenes(s) == [("2027-01-18T00:04", "A", ADA, 500)]
    (nota,) = [x for x in s.diario if x["que"] == "no todo"]
    assert (nota["decidido"], nota["pide"], nota["hecho"]) == (598, 500, 500)
    # What is decided before it is rounded is told too, and the stop looks at the rounded one.
    assert s.juicio.dinero["A"][0] == 299
    assert s.juicio.dinero["A"][1] == s.juicio.dinero["A"][2] == 250


def test_the_week_of_c_changes_on_monday_and_then_it_does_not_move(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, compra=[SOL], vende=[XRP])
    for dia in (MARTES, MIERCOLES):
        g.m.pon(SOL, 200)
        g.horas(dia, 0)
        g.diaria(dia)
    siguiente = LUNES + 7 * DIA
    g.horas(siguiente, 0)
    g.diaria(siguiente, compra=[ADA], vende=[XRP])
    s = g.sigue()
    assert [(t[5:10], c) for t, _, c, _ in ordenes(s)] == [
        ("01-18", SOL), ("01-18", XRP), ("01-25", ADA), ("01-25", SOL), ("01-25", XRP),
    ]  # fmt: skip
    assert set(tiene(s, "C")) == {ADA, XRP}


def test_with_less_than_twelve_candidates_nothing_is_due_and_what_there_was_is_closed(g):
    """The reader says so with two empty lists."""
    g.horas(LUNES, 0)
    g.diaria(LUNES, compra=[SOL], vende=[XRP])
    siguiente = LUNES + 7 * DIA
    g.horas(siguiente, 0)
    g.diaria(siguiente)
    assert g.sigue().cartera.vacia


def test_what_does_not_fit_of_c_is_tried_again_until_thursday_with_the_same_quantity(g):
    """625 of XRP: 200 each day, whatever its price and the capital are then."""
    for i, dia in enumerate((LUNES, MARTES, MIERCOLES, JUEVES, VIERNES)):
        g.m.pon(XRP, 2 + i, hondo=200 * (2 + i))
        g.horas(dia, 0)
        g.diaria(dia, compra=[XRP])
    s = g.sigue()
    assert [(t[8:10], q) for t, _, _, q in ordenes(s)] == [
        ("18", 200), ("19", 200), ("20", 200), ("21", 25),
    ]  # fmt: skip
    # What was decided counts once, and what was done of it, that of its day.
    assert s.juicio.dinero["C"][1:] == [1250, 400]
    assert all(x["tocaba"] == "2027-01-18" for x in libro_de(s.cartera, "orden"))


def test_the_opening_of_a_day_is_the_first_one_that_was_read(g):
    """Of two orders that were due on Monday, the second one is done on Tuesday, when that candle
    says something else. Found by the other program."""
    for i, dia in enumerate((LUNES, MARTES)):
        g.m.pon(XRP, 2, hondo=800)
        g.horas(dia, 0)
        g.m.velas[XRP][LUNES] = (D("1.9") + i, 2, 1000)
        g.diaria(dia, compra=[XRP])
    s = g.sigue()
    assert [q for *_, q in ordenes(s)] == [400, 225]
    assert s.aperturas == {(XRP, LUNES): D("1.9")}
    assert s.cartera.demora(s.aperturas) == fija(625 * D("0.1"))


def test_on_friday_it_is_late_for_c(g):
    for dia in (LUNES, MARTES, MIERCOLES, JUEVES, VIERNES):
        g.m.pon(XRP, 2, hondo=200)
        g.horas(dia, 0)
        g.diaria(dia, compra=[XRP])
    s = g.sigue()
    assert len(ordenes(s)) == 4 and tiene(s, "C") == {XRP: 400}


def test_a_monday_without_its_toma_passes_to_the_next_one(g):
    """With the capital and the prices of that day; the delay is still that of Monday."""
    g.horas(LUNES, 0)
    g.m.pon(XRP, 4)
    g.horas(MIERCOLES, 0)
    g.diaria(MIERCOLES, compra=[XRP])
    s = g.sigue()
    assert ordenes(s) == [("2027-01-20T00:04", "C", XRP, D("312.5"))]
    assert libro_de(s.cartera, "orden")[0]["tocaba"] == "2027-01-18"


def test_a_week_without_any_toma_until_friday_is_skipped(g):
    g.horas(VIERNES, 0)
    g.diaria(VIERNES, {SOL: "0.05"}, compra=[XRP])
    s = g.sigue()
    assert [(p, c) for _, p, c, _ in ordenes(s)] == [("A", SOL)]


def test_the_quantity_is_that_of_the_first_day_with_a_book(g):
    g.m.libros[XRP] = ([], [])
    g.horas(LUNES, 0)
    g.diaria(LUNES, compra=[XRP])
    g.m.pon(XRP, 4)
    g.horas(MARTES, 0)
    g.diaria(MARTES)
    s = g.sigue()
    assert ordenes(s) == [("2027-01-19T00:04", "C", XRP, D("312.5"))]
    # It was looked for on Monday, and it was not there: later is not the same.
    visto = s.juicio.vistos["cartera"][0]["ejecucion C"]
    assert (visto.hay, visto.se_vio) == (1250, 0)
    assert s.juicio.dinero["C"][1:] == [1250, 1250]


@pytest.mark.parametrize(
    "cambia",
    [
        {"tradeable": False},
        {"suspended": True},
        {"postOnly": True},
        {"platformsPermitted": ["dlt"]},
    ],
)
def test_one_that_cannot_be_traded_has_no_book(g, cambia):
    g.m.contratos[SOL] |= cambia
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05"})
    s = g.sigue()
    assert not ordenes(s)
    visto = s.juicio.vistos["cartera"][0]["ejecucion A"]
    assert (visto.hay, visto.se_vio) == (500, 0)


def test_from_one_that_is_not_for_europe_any_more_it_can_only_be_got_out(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05", ADA: "0.02"})
    for s in (SOL, ADA):
        g.m.contratos[s]["platformsPermitted"] = []
    g.horas(MARTES, 0)
    g.diaria(MARTES, {SOL: "0.02", ADA: "0.05"})
    s = g.sigue()
    (una,) = ordenes(s)[2:]
    assert una[:3] == ("2027-01-19T00:04", "A", SOL) and round(una[3], 2) == -3


def test_one_that_is_suspended_when_the_prices_come_has_no_book_either(g):
    g.m.tickers[SOL]["suspended"] = True
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05"})
    assert not ordenes(g.sigue())


def test_one_that_is_missing_twice_in_a_row_is_retired_before_anything_else(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05", ADA: "0.02"})
    suyo = {k: g.m.__dict__[k][SOL] for k in ("contratos", "tickers", "libros", "velas")}
    g.m.retira(SOL)
    g.horas(MARTES, 0)
    g.diaria(MARTES, {ADA: "0.02"})
    for k, x in suyo.items():
        g.m.__dict__[k][SOL] = x
    g.horas(MIERCOLES, 0)
    g.diaria(MIERCOLES, {SOL: "0.05", ADA: "0.02"})
    g.m.retira(SOL)
    for dia in (JUEVES, VIERNES):
        g.horas(dia, 0)
        g.diaria(dia, {ADA: "0.02"})
    s = g.sigue()
    (fuera,) = libro_de(s.cartera, "retira")
    assert fuera["contrato"] == SOL and fuera["t"].startswith("2027-01-22T00:03")
    assert D(fuera["castigo"]) == 50 and tiene(s, "A") == {ADA: 400}


# What is known, and when (SB5).


def test_no_order_looks_at_a_book_that_was_asked_for_before_it_was_decided(g, monkeypatch):
    g.horas(LUNES, 0)
    monkeypatch.setattr(captura, "ESPERA", -30)  # the books, before the last candle
    g.diaria(LUNES, {SOL: "0.05"}, compra=[XRP])
    monkeypatch.undo()
    g.horas(MARTES, 0)
    g.diaria(MARTES, {SOL: "0.05"})
    s = g.sigue()
    assert {t[8:10] for t, *_ in ordenes(s)} == {"19"}


def test_every_book_was_asked_for_after_everything_that_decides(g):
    for dia in (LUNES, MARTES, MIERCOLES):
        g.horas(dia, 0)
        g.diaria(dia, {SOL: "0.05", ADA: "0.03" if dia == MARTES else "0.01"}, compra=[XRP])
    tomas = {x["sha256"]: x for x in g.m.tomas}
    for x in libro_de(g.sigue().cartera, "orden"):
        ultima = tomas[x["toma"]]["empezada"]
        assert x["pedido"] > ultima and x["t"] >= x["recibido"]


def test_the_capital_is_that_of_midnight_or_of_the_three_hours_before(g):
    """The 18th is worth 10,000 by itself. Then bitcoin makes the account move each hour."""
    g.m.perpetuo("PF_XBTUSD", 50000)
    g.antes()
    g.horas(LUNES, 0)
    g.diaria(LUNES, {"PF_XBTUSD": "1"}, ka="1")
    for hora, precio in ((20, 52000), (21, 51000), (22, 50500)):
        g.m.pon("PF_XBTUSD", precio)
        g.horas(LUNES, hora)
    g.m.pon("PF_XBTUSD", 50000)
    g.diaria(MARTES, {"PF_XBTUSD": "1", SOL: "0.01"})
    s = g.sigue()
    (sol,) = [q for _, _, c, q in ordenes(s) if c == SOL]
    vale = D(next(x["valor"]["centro"] for x in libro_de(s.cartera, "valora")
                  if x["t"].startswith("2027-01-18T22")))  # fmt: skip
    assert 10090 < vale < 10100 and sol == al_paso(vale / 10000, D("0.0001"))


def test_without_any_of_the_four_nothing_is_done_that_day(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05"})
    g.horas(LUNES, 20)
    g.diaria(MARTES, {ADA: "0.05"})
    s = g.sigue()
    assert tiene(s, "A") == {SOL: 5}
    assert s.diario[-1]["que"] == "sin capital"


def test_a_midnight_toma_that_overlaps_the_daily_one_is_not_known_yet(g):
    """Each one may be five minutes late: what is done is done with the capital of before."""
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.5"})
    g.m.pon(SOL, 110)
    g.horas(LUNES, 23)
    g.m.pon(SOL, 100)
    g.m.horaria(a_las(MARTES), tarde=3 * MINUTO)
    g.diaria(MARTES, {SOL: "0.5", ADA: "0.01"})
    s = g.sigue()
    (ada,) = [q for _, _, c, q in ordenes(s) if c == ADA]
    vale = D(next(x["valor"]["centro"] for x in libro_de(s.cartera, "valora")
                  if x["t"].startswith("2027-01-18T23")))  # fmt: skip
    assert vale > 10490 and ada == al_paso(vale / 50, D("0.0001"))
    valen = [x["t"] for x in libro_de(s.cartera, "valora")]
    assert valen == sorted(valen)


def test_what_the_reader_decides_has_to_be_of_the_same_toma(g):
    g.horas(LUNES, 0)
    g.diaria(LUNES, {SOL: "0.05"})
    bueno = dict(g.dias), dict(g.semanas)
    g.dias[LUNES] = ("otra", {})
    with pytest.raises(NoCuadra, match="no hay decisión"):
        g.sigue()
    g.dias = {}
    with pytest.raises(NoCuadra, match="no hay decisión"):
        g.sigue()
    g.dias, g.semanas = bueno
    g.semanas[LUNES] = type(g.semanas[LUNES])("otra", (), (), D(1), D(1))
    with pytest.raises(NoCuadra, match="semana del 2027-01-18"):
        g.sigue()


def test_a_daily_toma_without_contracts_is_as_if_it_had_not_come(g):
    g.horas(LUNES, 0)
    g.m.calla.add("/instruments")
    g.diaria(LUNES, {SOL: "0.05"})
    del g.dias[LUNES], g.semanas[LUNES]  # nor does the reader decide
    g.m.calla.clear()
    g.horas(MARTES, 0)
    g.diaria(MARTES, {SOL: "0.05"}, compra=[XRP])
    s = g.sigue()
    assert {t[8:10] for t, *_ in ordenes(s)} == {"19"}
    assert libro_de(s.cartera, "orden")[0]["tocaba"] == "2027-01-18"


def test_the_table_of_margins_is_that_of_europe_or_none(g):
    m = Mercado()
    fila = {"numNonContractUnits": 5, "initialMargin": "0.2", "maintenanceMargin": "0.1"}
    for tabla, sale in (
        ([fila, fila | {"numNonContractUnits": 0, "initialMargin": "0.1"}], 2),
        ([fila | {"initialMargin": "nada"}], 0),
        ([fila | {"maintenanceMargin": 0}], 0),
        (["fila"], 0),
        (None, 0),
    ):
        g.m.contratos[SOL]["marginSchedules"] = {"europa": {"retail": tabla}}
        linea = g.m.diaria(LUNES)
        from kbot.sombra.toma import lee

        cuerpo = (g.m.raiz / "2027-01-18" / linea["archivo"]).read_bytes()
        import gzip

        m.aprende(lee(gzip.decompress(cuerpo)))
        assert len(m.niveles[SOL]) == sale
        assert list(m.niveles[SOL]) == sorted(m.niveles[SOL])
        shutil.rmtree(g.m.raiz / "2027-01-18")
