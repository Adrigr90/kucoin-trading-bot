"""What is read of a toma (``02`` §12.9.4, §12.9.8; SB6, SB9, SB11)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from kbot.sombra import captura, toma
from tests.unit.sombra.apoyo import API, DIA, VELAS, C, F, Mundo, escribe, utc
from tests.unit.sombra.test_captura import Virtual

D = Decimal
VIERNES = date(2027, 3, 26)


def mundo(raiz):
    m = Mundo(raiz)
    m.perpetuo("PF_XBTUSD", 50000)
    m.perpetuo("PF_ETHUSD", 2000, category="Layer 1")
    m.trimestral("XBT", VIERNES, 50500)
    m.trimestral("XBT", date(2027, 6, 25), 51000)
    m.trimestral("ETH", VIERNES, 2010)
    m.contado("XBT", 50010)
    m.contado("ETH", 2001)
    m.velas["PF_XBTUSD"] = {VIERNES - i * DIA: (50000 + i, 50001 + i, 7) for i in range(30)}
    m.minutos["XBT"] = {utc(2027, 3, 26, 7, 25) + timedelta(minutes=i): (1, 2) for i in range(40)}
    return m


def una(m):
    (t,) = toma.tomas(m.raiz)
    return t


def test_what_the_capture_keeps_is_what_these_tests_write(tmp_path):
    """Both, of the same Kraken: the same addresses, and the same is read of them."""
    m = mundo(tmp_path / "a")

    class Kraken(httpx.AsyncBaseTransport):
        async def handle_async_request(self, peticion):
            codigo, dicho = m.responde(str(peticion.url))
            cuerpo = json.dumps(dicho, default=str).encode()
            return httpx.Response(codigo, stream=httpx.ByteStream(cuerpo))

    def captura_de_verdad(clase, empezada):
        loop = Virtual()

        async def corre():
            async with httpx.AsyncClient(transport=Kraken()) as cliente:
                raiz = tmp_path / "b"
                raiz.mkdir(exist_ok=True)
                await captura.captura(
                    raiz, clase, cliente, mono=loop.time, libre=lambda _: 10**12,
                    ahora=lambda: empezada + timedelta(seconds=loop.time()),
                )  # fmt: skip

        try:
            loop.run_until_complete(corre())
        finally:
            loop.close()

    horas = [utc(2027, 3, 26, 7), utc(2027, 3, 26, 8, 20)]
    for hora in horas:
        m.horaria(hora)
        captura_de_verdad("horaria", hora + toma.CADA_HORA)
    m.diaria(VIERNES)
    captura_de_verdad("diaria", utc(2027, 3, 26) + toma.DIARIA)
    nuestras, suyas = (list(toma.tomas(tmp_path / x)) for x in "ab")
    assert [t.de for t in nuestras] == [utc(2027, 3, 26), *horas]
    for n, s in zip(nuestras, suyas, strict=True):
        assert (n.clase, n.de, n.empezada) == (s.clase, s.de, s.empezada)
        assert {u: r.dicho for u, r in n.respuestas.items()} == {
            u: r.dicho for u, r in s.respuestas.items()
        }


def test_what_an_hourly_one_says(tmp_path):
    m = mundo(tmp_path)
    m.tickers["PF_XBTUSD"]["fundingRate"] = -0.0438317
    m.horaria(utc(2027, 3, 26, 8, 20))
    t = una(m)
    assert t.marca("PF_XBTUSD") == 50000
    assert t.tasa("PF_XBTUSD") == D("-0.0438317"), "as it is written, and not as a float has it"
    assert t.indice("XBT") == 50010
    assert t.contado("XBT").medio == 50010
    assert t.libro("FF_XBTUSD_270326").medio == 50500
    assert t.libro("PF_XBTUSD") is None, "that one is of the daily toma"
    assert t.contado("XBT").pedido == utc(2027, 3, 26, 8, 20) + timedelta(seconds=40.4)
    assert t.contado("XBT").recibido == utc(2027, 3, 26, 8, 20) + timedelta(seconds=40.6)
    minutos = t.minutos("XBT")
    assert (min(minutos), max(minutos)) == (utc(2027, 3, 26, 7, 25), utc(2027, 3, 26, 8, 4))
    assert set(minutos.values()) == {(1, 2)}
    assert t.minutos("ETH") == {}


def test_what_a_daily_one_says(tmp_path):
    m = mundo(tmp_path)
    m.velas["PF_XBTUSD"] |= {VIERNES - 3 * DIA: (0, 5, 5), VIERNES - 4 * DIA: (5, 5, -1)}
    m.diaria(VIERNES)
    t = una(m)
    dias = t.dias["PF_XBTUSD"]
    assert dias[VIERNES] == toma.Vela(D(50000), D(50001), D(7)), "also the one of today"
    assert VIERNES - 3 * DIA not in dias
    assert VIERNES - 4 * DIA not in dias
    assert len(dias) == 28
    assert t.dias["PF_ETHUSD"] == {}
    assert t.instruments["PF_ETHUSD"]["contractSize"] == 1
    assert t.libro("PF_ETHUSD").medio == 2000


@pytest.mark.parametrize(
    ("compras", "ventas", "medio"),
    [
        ([[98, 1], [99, 2], [97, 1]], [[103, 1], [101, 2]], 100),  # as Kraken gives them: no order
        ([[99, 1], [100, 0]], [[100, 0], [101, 1]], 100),  # nobody is at a price of zero contracts
        ([[100, 1]], [[100, 1]], None),
        ([[101, 1]], [[100, 1]], None),
        ([], [[100, 1]], None),
        ([[100, 1]], [], None),
        ([[100, 0]], [[101, 1]], None),
        ([[99, -1]], [[101, 1]], None),
        ([[0, 1]], [[101, 1]], None),
        ([["nada", 1]], [[101, 1]], None),
        ([[99]], [[101, 1]], None),
        ([99, 1], [[101, 1]], None),
        ("todo", [[101, 1]], None),
        (None, None, None),
    ],
)
def test_sb6_a_book_is_good_or_it_is_not_there(tmp_path, compras, ventas, medio):
    m = mundo(tmp_path)
    m.libros["PF_XBTUSD"] = (compras, ventas)
    m.diaria(VIERNES)
    leido = una(m).libro("PF_XBTUSD")
    assert (leido and leido.medio) == medio
    if leido:
        assert leido.compras == tuple(sorted(leido.compras, reverse=True))
        assert leido.ventas == tuple(sorted(leido.ventas))


@pytest.mark.parametrize(
    ("codigo", "cuerpo"),
    [
        (500, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": 1}]}'),
        (200, '{"result": "error", "tickers": [{"symbol": "PF_XBTUSD", "markPrice": 1}]}'),
        (200, '{"error": ["no"], "tickers": [{"symbol": "PF_XBTUSD", "markPrice": 1}]}'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": NaN}]}'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": 1e999999999999999999999}]}'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": -1}]}'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": true}]}'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD"}]}'),
        (200, '{"tickers": [{"symbol": 7, "markPrice": 1}, null]}'),
        (200, '{"tickers": {"symbol": "PF_XBTUSD", "markPrice": 1}}'),
        (200, '[{"symbol": "PF_XBTUSD", "markPrice": 1}]'),
        (200, '{"tickers": [{"symbol": "PF_XBTUSD", "markPrice": 1}]'),
        (200, "[" * 200_000),
        (200, None),
    ],
)
def test_sb9_what_is_not_good_is_not_there(codigo, cuerpo):
    lineas = [
        {"toma": "horaria", "version": 1, "empezada": "2027-03-26T08:00:40Z"},
        {
            "url": f"{API}/tickers",
            "pedida": "2027-03-26T08:00:40Z",
            "recibida": "2027-03-26T08:00:41Z",
            "codigo": codigo,
        }
        | ({} if cuerpo is None else {"cuerpo": cuerpo}),
        {"acabada": "2027-03-26T08:00:42Z", "fin": "entera"},
    ]
    t = toma.lee("\n".join(map(json.dumps, lineas)).encode())
    assert t.marca("PF_XBTUSD") is None
    assert t.indice("XBT") is None


def test_the_last_answer_of_an_address_is_the_one_that_counts():
    """It is asked again when it fails, and the second one may be good."""

    def linea(codigo, precio, s):
        cuerpo = json.dumps({"tickers": [{"symbol": "A", "markPrice": precio}]})
        cuando = f"2027-03-26T08:00:{s}Z"
        return {"url": f"{API}/tickers", "pedida": cuando, "recibida": cuando, "codigo": codigo,
                "cuerpo": cuerpo}  # fmt: skip

    cabeza = {"toma": "horaria", "version": 1, "empezada": "2027-03-26T08:00:40Z"}
    lineas = [cabeza, linea(500, 1, 41), linea(200, 2, 46), {"acabada": "", "fin": "entera"}]
    assert toma.lee("\n".join(map(json.dumps, lineas)).encode()).marca("A") == 2


@pytest.mark.parametrize(
    ("clase", "empezada", "de"),
    [
        ("horaria", utc(2027, 3, 26, 1, 0, 40), utc(2027, 3, 26, 1)),
        ("horaria", utc(2027, 3, 26, 1, 5, 40), utc(2027, 3, 26, 1)),
        ("horaria", utc(2027, 3, 26, 1, 5, 40, 1), None),
        ("horaria", utc(2027, 3, 26, 1, 0, 39), None),
        ("horaria", utc(2027, 3, 26, 1, 20, 40), None),
        ("horaria", utc(2027, 3, 26, 8, 20, 40), utc(2027, 3, 26, 8, 20)),
        ("horaria", utc(2027, 3, 26, 8, 25, 40), utc(2027, 3, 26, 8, 20)),
        ("horaria", utc(2027, 3, 26, 8, 19, 59), None),
        ("diaria", utc(2027, 3, 26, 0, 3, 40), utc(2027, 3, 26)),
        ("diaria", utc(2027, 3, 26, 0, 8, 40), utc(2027, 3, 26)),
        ("diaria", utc(2027, 3, 26, 0, 8, 41), None),
        ("diaria", utc(2027, 3, 26, 0, 3, 39), None),
        ("diaria", utc(2027, 3, 26, 1, 3, 40), None),
    ],
)
def test_sb9_on_time_is_five_minutes_late_at_most(clase, empezada, de):
    assert toma.hora_de(clase, empezada) == de


def test_sb11_the_first_one_of_each_hour_whatever_the_order_they_came_in(tmp_path):
    """Two of the same hour and one by hand, in two folders with their lines the other way round."""

    def puntos(raiz, orden):
        m = mundo(raiz)
        hechas = [
            lambda: m.horaria(utc(2027, 3, 26, 1), timedelta(seconds=9)),
            lambda: m.horaria(utc(2027, 3, 26, 1)),
            lambda: m.horaria(utc(2027, 3, 26, 1), timedelta(minutes=30)),
            lambda: m.diaria(VIERNES),
            lambda: m.horaria(utc(2027, 3, 26)),
        ]
        for i in orden:
            hechas[i]()
        return [(t.clase, t.de, t.empezada, t.huella) for t in toma.tomas(raiz)]

    uno = puntos(tmp_path / "a", [0, 1, 2, 3, 4])
    assert uno == puntos(tmp_path / "b", [4, 3, 2, 1, 0]) == puntos(tmp_path / "c", [2, 4, 0, 3, 1])
    assert [(c, d) for c, d, _, _ in uno] == [
        ("horaria", utc(2027, 3, 26)), ("diaria", utc(2027, 3, 26)),
        ("horaria", utc(2027, 3, 26, 1)),
    ]  # fmt: skip
    assert uno[-1][2] == utc(2027, 3, 26, 1, 0, 40)
    assert [t.clase for t in toma.tomas(tmp_path / "a", ["diaria"])] == ["diaria"]


def test_a_file_that_is_not_what_its_line_says_stops_everything(tmp_path):
    m = mundo(tmp_path)
    linea = m.horaria(utc(2027, 3, 26, 1))
    m.horaria(utc(2027, 3, 26, 2))
    ruta = tmp_path / "2027-03-26" / linea["archivo"]
    otra = escribe(tmp_path / "aparte", "horaria", utc(2027, 3, 26, 1), b"otra cosa\n")
    ruta.write_bytes((tmp_path / "aparte" / "2027-03-26" / otra["archivo"]).read_bytes())
    with pytest.raises(toma.NoEsUnaToma, match="no es lo que dice su línea"):
        list(toma.tomas(tmp_path))
    ruta.unlink()
    with pytest.raises(FileNotFoundError):
        list(toma.tomas(tmp_path))


@pytest.mark.parametrize(
    "miente",
    [
        {"fuente": "diaria", "empezada": "2027-03-26T00:03:40Z"},
        {"empezada": "2027-03-26T01:00:41Z"},
    ],
)
def test_a_line_that_says_another_hour_stops_everything_too(tmp_path, miente):
    """Its file is good, and its fingerprint is that one: it is the line that lies."""
    linea = mundo(tmp_path).horaria(utc(2027, 3, 26, 1))
    indice = tmp_path / "2027-03-26" / "indice.jsonl"
    indice.write_bytes((json.dumps(linea | miente) + "\n").encode())
    with pytest.raises(toma.NoEsUnaToma, match="su línea dice otra hora"):
        list(toma.tomas(tmp_path))


def test_from_an_hour_and_until_an_instant(tmp_path):
    """The hour counts; of the instant, only what began before."""
    m = mundo(tmp_path)
    for hora in range(4):
        m.horaria(utc(2027, 3, 26, hora))
    empieza = utc(2027, 3, 26, 2, 0, 40)

    def horas(**de):
        return [t.de.hour for t in toma.tomas(tmp_path, **de)]

    assert horas(desde=utc(2027, 3, 26, 2)) == [2, 3]
    assert horas(desde=utc(2027, 3, 26, 2, 0, 1)) == [3]
    assert horas(hasta=empieza) == [0, 1]
    assert horas(hasta=empieza + timedelta(microseconds=1)) == [0, 1, 2]
    assert horas(desde=utc(2027, 3, 26, 1), hasta=empieza) == [1]


def test_each_one_is_read_when_its_turn_comes(tmp_path):
    """They are thousands: what is wrong with one is not known before getting to it."""
    m = mundo(tmp_path)
    m.horaria(utc(2027, 3, 26, 1))
    linea = m.horaria(utc(2027, 3, 26, 2))
    (tmp_path / "2027-03-26" / linea["archivo"]).unlink()
    todas = toma.tomas(tmp_path)
    assert next(todas).de.hour == 1
    with pytest.raises(FileNotFoundError):
        next(todas)
    assert len(list(toma.tomas(tmp_path, hasta=utc(2027, 3, 26, 2)))) == 1


def test_a_line_that_a_crash_cut_is_no_toma(tmp_path):
    m = mundo(tmp_path)
    m.horaria(utc(2027, 3, 26, 1))
    with (tmp_path / "2027-03-26" / "indice.jsonl").open("ab") as f:
        f.write(b'{"fuente": "horaria", "sha2')
    assert len(list(toma.tomas(tmp_path))) == 1


@pytest.mark.parametrize(
    "cuerpo",
    [b"", b"{}\n{}\n", b'{"toma": "horaria"}\n{}\n', b"nada\n{}\n",
     b'{"toma": "horaria", "empezada": "2027-03-26T08:00:40"}\n{}\n'],
)  # fmt: skip
def test_what_is_not_a_toma_is_said(cuerpo):
    with pytest.raises(toma.NoEsUnaToma):
        toma.lee(cuerpo)


@given(st.one_of(st.none(), st.booleans(), st.floats(), st.text(), st.lists(st.integers())))
def test_a_number_is_a_finite_one_or_nothing(dicho):
    valor = toma.numero(dicho)
    assert valor is None or (isinstance(dicho, str) and valor.is_finite())


def test_the_index_is_that_of_what_expires_and_else_that_of_the_perpetual(tmp_path):
    m = mundo(tmp_path)
    m.tickers["PF_XBTUSD"]["indexPrice"] = 7
    m.horaria(utc(2027, 3, 26, 1))
    del m.tickers["FF_XBTUSD_270326"]["indexPrice"]
    m.tickers["FF_XBTUSD_270625"]["indexPrice"] = 8
    m.horaria(utc(2027, 3, 26, 2))
    del m.tickers["FF_XBTUSD_270625"]["indexPrice"]
    m.horaria(utc(2027, 3, 26, 3))
    assert [t.indice("XBT") for t in toma.tomas(tmp_path)] == [50010, 8, 7]


def test_an_address_is_what_the_capture_asks():
    """If the capture changes one, this has to know."""
    assert captura.libro("PF_XBTUSD") == f"{API}/orderbook?symbol=PF_XBTUSD"
    assert VELAS.startswith(F)
    assert C == "https://api.kraken.com"
    assert datetime(2027, 1, 1, tzinfo=UTC) == utc(2027, 1, 1)
