"""The signals of the portfolio (``02`` §12.9.2; SB1, SB5) against the functions of the study."""

from __future__ import annotations

import warnings
from datetime import date, timedelta

import numpy as np
import pytest

from kbot.sombra.senales import Dia, Panel, dentro, volatilidad
from tests.unit.sombra import estudio

LUNES = date(2024, 1, 1)
COSTE, FINANCIACION = 0.0010, 0.11


def mercado(semilla, dias=430, contratos=30):
    """Random days: some contracts begin late, some are retired, some have days without candle, and
    each one moves as much as it likes. One never moves, and one trades nothing."""
    rng = np.random.default_rng(semilla)
    forma = (dias, contratos)
    cuanto = rng.uniform(0.005, 0.12, contratos)
    cuanto[0] = 0.0
    salto = rng.normal(0.0005, 1, forma) * cuanto
    cierra = 10 ** rng.uniform(-4, 4, contratos) * np.exp(np.cumsum(salto, 0))
    abre = np.vstack([cierra[:1], cierra[:-1]]) * np.exp(rng.normal(0, 0.1, forma) * cuanto)
    dinero = rng.lognormal(0, 1, forma) * 10 ** rng.uniform(3, 8, contratos)
    dinero[:, 1] = 0.0
    hay = rng.random(forma) > rng.choice([0, 0, 0.01, 0.1], contratos)
    for j in range(2, contratos):
        if rng.random() < 0.3:
            hay[: rng.integers(1, dias), j] = False
        if rng.random() < 0.3:
            hay[rng.integers(1, dias) :, j] = False
    # As a candle says it: the volume, and not the money.
    volumen = dinero / cierra
    abre, cierra, volumen = (np.where(hay, x, np.nan) for x in (abre, cierra, volumen))
    return abre, cierra, volumen


def panel(abre, cierra, volumen, hasta=None, permitidos=None):
    """The same days, as the program has them. ``hasta`` cuts what is not known yet."""
    nombres = [f"PF_{j:03}USD" for j in range(cierra.shape[1])]
    velas = {
        par: {
            LUNES + timedelta(days=int(i)): Dia(
                *map(float, (abre[i, j], cierra[i, j], volumen[i, j]))
            )
            for i in np.flatnonzero(~np.isnan(cierra[:hasta, j]))
        }
        for j, par in enumerate(nombres)
    }
    return Panel(
        LUNES, hasta or len(cierra), velas, permitidos or (lambda _dia: frozenset(nombres))
    )


def del_estudio(abre, cierra, volumen):
    dias = [LUNES + timedelta(days=i) for i in range(len(cierra))]
    lista = estudio.universo(dias, cierra, volumen * cierra)
    with warnings.catch_warnings():  # numpy's, of a contract that has no day yet
        warnings.simplefilter("ignore", RuntimeWarning)
        vol = estudio.volatilidad(cierra)
    tope = np.minimum(0.25 / np.where(np.isnan(vol), 1, np.where(vol == 0, 1e-9, vol)), 2)
    dentro_ = estudio.senales(cierra)
    peso = np.nan_to_num(np.where(lista & ~np.isnan(vol), dentro_ * tope / 20, 0))
    return dias, lista, vol, peso


def nombres(fila):
    return {f"PF_{j:03}USD" for j in np.flatnonzero(fila)}


@pytest.mark.parametrize("semilla", range(6))
def test_sb1_every_day_it_wants_what_the_study_wanted(semilla):
    """Lists, weights, contracts of C and the two curves, with random markets."""
    abre, cierra, volumen = mercado(semilla)
    dias, lista, vol, peso = del_estudio(abre, cierra, volumen)
    nuestro = panel(abre, cierra, volumen)
    semanas = 0
    for t in range(1, len(dias)):
        assert nuestro.listas[t] == nombres(lista[t]), dias[t]
        pesos = nuestro.pesos(t)
        assert pesos.keys() == nombres(peso[t]), dias[t]
        for par, w in pesos.items():
            assert w == pytest.approx(peso[t, int(par[3:6])], rel=1e-9)
        if t > 30 and dias[t].weekday() == 0:
            suyo = estudio.elegidas(abre, cierra, lista, vol, t)
            compra, vende = nuestro.piernas(t, se_abre=True)
            assert (set(compra), set(vende)) == (nombres(suyo > 0), nombres(suyo < 0)), dias[t]
            semanas += bool(compra)
    assert semanas > 20
    a = estudio.corre(abre, cierra, peso, COSTE, FINANCIACION)[0]
    c = estudio.tranquilas_sola(dias, abre, cierra, lista, vol, COSTE)
    assert nuestro._sola_a() == pytest.approx(a, rel=1e-9)
    assert nuestro._sola_c() == pytest.approx(c, rel=1e-9)


@pytest.mark.parametrize("semilla", range(6))
def test_sb1_what_it_decides_for_tomorrow_is_what_the_study_did_that_day(semilla):
    """The program only has the days before. The study had them all, and looked no further."""
    abre, cierra, volumen = mercado(semilla)
    dias, lista, vol, peso = del_estudio(abre, cierra, volumen)
    solas = (
        estudio.corre(abre, cierra, peso, COSTE, FINANCIACION)[0],
        estudio.tranquilas_sola(dias, abre, cierra, lista, vol, COSTE),
    )
    r = np.column_stack([np.concatenate([[0], np.nan_to_num(v[1:] / v[:-1] - 1)]) for v in solas])
    hubo = 0
    for t in range(7 * 20, len(dias), 7 * 13):
        assert dias[t].weekday() == 0
        z = r[t - 90 : t]
        s = z.std(0, ddof=1) * 365**0.5
        k = np.where((z != 0).sum(0) >= 45, np.minimum(0.04 / np.where(s > 0, s, 1), 1), 0)
        ayer = panel(abre, cierra, volumen, hasta=t)
        semana, pesos = ayer.de_la_semana(), ayer.del_dia()
        assert (semana.ka, semana.kc) == pytest.approx(tuple(k), rel=1e-9)
        # One without a candle yesterday stays as it is (§12.9.8): its weight is not asked for. The
        # study gave it that of its last close, because it knew that it would come back.
        w = np.where(np.isnan(cierra[t - 1]), 0, peso[t - 1])
        w = w / max(w.sum(), 1)
        assert pesos.keys() == nombres(w)
        assert [pesos[x] for x in sorted(pesos)] == pytest.approx(list(w[w > 0]), rel=1e-9)
        # What opens that day is not known the day before: the study asked for it, and here it is
        # the book that says so.
        suyo = estudio.elegidas(np.nan_to_num(abre, nan=1.0), cierra, lista, vol, t)
        assert set(semana.compra) == nombres(suyo > 0)
        assert set(semana.vende) == nombres(suyo < 0)
        hubo += semana.kc > 0 and semana.ka > 0 and bool(semana.compra)
    assert hubo


def test_sb5_what_comes_later_changes_nothing_of_before():
    """Two markets that are the same until a day, and then are not."""
    uno, otro = mercado(1), mercado(2)
    corte = 300
    junto = [np.vstack([a[:corte], b[corte:]]) for a, b in zip(uno, otro, strict=True)]
    p, q = panel(*uno), panel(*junto)
    for t in range(1, corte):
        assert p.listas[t] == q.listas[t]
        con_vela = nombres(~np.isnan(uno[1][t]))
        suyos, otros = (
            {par: w for par, w in x.pesos(t).items() if par in con_vela} for x in (p, q)
        )
        assert suyos == otros
    assert p.piernas(corte - 6, se_abre=True) == q.piernas(corte - 6, se_abre=True)
    assert p._sola_a()[:corte] == q._sola_a()[:corte]
    assert p._sola_c()[:corte] == q._sola_c()[:corte]
    assert p._sola_a() != q._sola_a()


def test_only_those_that_can_be_traded_are_in_the_list_of_the_month():
    abre, cierra, volumen = mercado(3)
    todos = panel(abre, cierra, volumen)
    febrero = date(2025, 2, 1)
    t = (febrero - LUNES).days
    fuera = sorted(todos.listas[t])[:5]

    def sin_cinco(dia):
        return frozenset(todos.velas) - (set(fuera) if dia == febrero else set())

    otros = panel(abre, cierra, volumen, permitidos=sin_cinco)
    assert otros.listas[:t] == todos.listas[:t]
    assert not otros.listas[t] & set(fuera)
    assert len(otros.listas[t]) <= 20


def plano(dias, contratos=20, mueve=0.01):
    """Contracts that go up and down by the same, each one a bit more than the one before."""
    lado = np.where(np.arange(dias) % 2, 1.0, -1.0)[:, None]
    cierra = 100 * np.exp(lado * mueve * np.arange(1, contratos + 1))
    return cierra, cierra.copy(), np.full(cierra.shape, 1000.0)


@pytest.mark.parametrize(("contratos", "cuantos"), [(11, 0), (12, 4), (20, 4)])
def test_c_needs_twelve_to_choose_from(contratos, cuantos):
    semana = panel(*plano(7 * 20, contratos)).de_la_semana()
    assert (len(semana.compra), len(semana.vende)) == (cuantos, cuantos)
    if cuantos:
        assert semana.compra == tuple(f"PF_{j:03}USD" for j in range(4))
        assert semana.vende == tuple(f"PF_{j:03}USD" for j in range(contratos - 4, contratos))


def test_a_piece_that_has_hardly_moved_is_given_nothing():
    """Forty-five days with movement, out of the last ninety."""
    junto = panel(*plano(7 * 20))
    for quietos, hay in ((45, True), (46, False)):
        curva = [1.0] + [1.0] * quietos
        for i in range(90 - quietos):
            curva.append(curva[-1] * (1.02 if i % 2 else 0.99))
        assert (junto._tamano(curva) > 0) is hay
    assert junto._tamano([1.0] * 91) == 0
    assert junto._tamano([1.01**i for i in range(90)]) == 0, "eighty-nine returns are not ninety"
    # What moves little is not given more than all of it.
    assert junto._tamano([1 + 1e-6 * (i % 2) for i in range(91)]) == 1


def test_if_the_weights_pass_one_they_are_shared_out():
    """Twenty that go up every day, and hardly move: 2/20 each, which is twice the capital."""
    sube = 100 * 1.0001 ** np.arange(7 * 60)[:, None] * np.ones(20)
    pesos = panel(sube, sube, np.full(sube.shape, 1000.0)).del_dia()
    assert len(pesos) == 20
    assert sum(pesos.values()) == pytest.approx(1)
    assert panel(sube, sube, np.full(sube.shape, 1000.0)).pesos(7 * 60 - 1)["PF_000USD"] == 0.1


@pytest.mark.parametrize("n", [5, 10, 20])
def test_it_gets_in_at_the_highest_close_and_out_below_a_stop_that_only_goes_up(n):
    """By hand, with the window of ``n`` days: the longer ones are still without their days."""
    antes = [100.0 - i for i in range(n)]  # down every day: nothing gets in
    largo = [*antes, 200.0, 201.0]
    assert dentro(largo)[: n - 1] == [0] * (n - 1)
    assert dentro(largo)[n] > 0
    menor = min(*antes[2:], 200.0, 201.0)
    stop = (201.0 + menor) / 2
    assert dentro([*largo, stop])[-1] >= 1, "at the stop it is still in"
    if n == 5:
        assert dentro([*largo, stop - 0.01])[-1] == 0


def test_a_day_without_a_candle_is_the_one_before_and_few_closes_say_nothing():
    con_hueco = [1.0, 2.0, None, 3.0, 4.0, 5.0, None, 6.0]
    lleno = [1.0, 2.0, 2.0, 3.0, 4.0, 5.0, 5.0, 6.0]
    assert dentro([None, *con_hueco, None]) == [0, *dentro(lleno), 0]
    assert dentro([1.0, 2.0, 3.0, 4.0, 5.0]) == [0] * 5
    assert volatilidad([1.0] * 90 + [2.0])[-1] is not None
    assert volatilidad([1.0] * 90)[-1] is None, "ninety closes are eighty-nine days"


def test_sixty_returns_are_enough_and_fifty_nine_are_not():
    """A gap costs two of them: the one that ends in it and the one that begins."""
    cierres = [100.0 + i % 3 for i in range(100)]
    for huecos, hay in ((15, True), (16, False)):
        con = list(cierres)
        for i in range(huecos):
            con[20 + 3 * i] = None
        assert (volatilidad(con)[-1] is not None) is hay
