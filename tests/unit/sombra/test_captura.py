"""The capture (``02`` §12.9.4; SB4), against a Kraken that answers what the test says, with a
clock of its own: nothing here waits for real."""

from __future__ import annotations

import asyncio
import gzip
import json
import sys
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.sombra import captura
from kbot.upload.durable import FileOps

T0 = datetime(2027, 3, 26, 8, 20, 40, tzinfo=UTC)
F, C = captura.FUTUROS, captura.CONTADO
API, VELAS = f"{F}/derivatives/api/v3", f"{F}/api/charts/v1"


class Virtual(asyncio.SelectorEventLoop):
    """What it would wait, it jumps."""

    def __init__(self):
        super().__init__()
        self._t, mira = 0.0, self._selector.select

        def salta(espera):
            assert espera is not None, "nobody is ever going to wake up"
            self._t += espera
            return mira(0)

        self._selector.select = salta

    def time(self):
        return self._t


def contrato(simbolo, **mas):
    return {"symbol": simbolo, "tag": "perpetual", "category": "Layer 1"} | mas


TICKERS = {
    "result": "success",
    "tickers": [
        contrato("PF_XBTUSD"),
        contrato("FF_ETHUSD_270625", tag="semiannual"),
        contrato("FF_XBTUSD_270625", tag="semiannual"),
        contrato("FF_XBTUSD_270326", tag="day"),  # a quarter, on its last day
        contrato("FF_XBTUSD_270402", tag="week"),
        contrato("FF_XBTUSD_271001", tag="quarter"),  # Kraken moves a date
        contrato("FF_SOLUSD_270625", tag="quarter"),
        contrato("FF_XBTUSD_270625&otra=1", tag="quarter"),
    ],
}
INSTRUMENTS = {
    "result": "success",
    "instruments": [
        contrato("PF_ETHUSD"),
        contrato("PF_ADAUSD", tradeable=False),
        contrato("PF_WUSD", category="Nueva"),
        contrato("PF_EURUSD", category="Forex"),
        contrato("PF_AAPLXUSD", category="xStocks"),
        contrato("FF_XBTUSD_270326"),
        contrato("PF_XBTUSD/../../otra"),
        {"symbol": None},
        "nada",
    ],
}


class Kraken(httpx.AsyncBaseTransport):
    """``di`` says what to answer to an address: a response, an exception, or a list of them, one
    for each time. ``tarda``, in seconds."""

    def __init__(self, di=None, tarda=0.05):
        self.di, self.tarda, self.pedidas = di or {}, tarda, []

    async def handle_async_request(self, peticion):
        loop = asyncio.get_running_loop()
        url = str(peticion.url)
        self.pedidas.append((loop.time(), url))
        algo = self.di.get(url, self.di.get("*"))
        if isinstance(algo, list):
            algo = algo.pop(0) if len(algo) > 1 else algo[0]
        if callable(algo):
            algo = algo()
        tarda = self.tarda(url) if callable(self.tarda) else self.tarda
        await asyncio.sleep(tarda)
        if isinstance(algo, Exception):
            raise algo
        if algo is None:
            de_serie = {f"{API}/tickers": TICKERS, f"{API}/instruments": INSTRUMENTS}
            algo = de_serie.get(url, {"a": 1})
        if isinstance(algo, dict):
            algo = (200, json.dumps(algo).encode())
        codigo, cuerpo, *cabeceras = algo
        return httpx.Response(
            codigo,
            headers={"date": "hoy"} | (cabeceras[0] if cabeceras else {}),
            stream=httpx.ByteStream(cuerpo),
        )

    @property
    def urls(self):
        return [url for _, url in self.pedidas]


def corre(raiz, clase, kraken, t0=T0, **mas):
    """One toma in virtual time. Returns its line, and how long it took."""
    loop = Virtual()

    async def una():
        async with httpx.AsyncClient(transport=kraken) as cliente:
            opciones = {
                "ahora": lambda: t0 + timedelta(seconds=loop.time()),
                "mono": loop.time,
                "libre": lambda _: 10**12,
            } | mas
            return await captura.captura(raiz, clase, cliente, **opciones)

    try:
        return loop.run_until_complete(una()), loop.time()
    finally:
        loop.close()


def lee(raiz, linea):
    return abre(raiz / linea["empezada"][:10] / linea["archivo"])


def abre(archivo):
    return [json.loads(x) for x in gzip.decompress(archivo.read_bytes()).splitlines()]


def indices(raiz):
    return [
        json.loads(x)
        for f in sorted(raiz.glob("*/indice.jsonl"))
        for x in f.read_text(encoding="utf-8").splitlines()
    ]


ENTREGA = "1m?from=1806045900&to=1806048240"  # from 07:25 to 08:04 of the 26th of March
HORARIA = [
    f"{API}/tickers",
    f"{C}/0/public/Depth?pair=XBTUSD&count=500",
    f"{API}/orderbook?symbol=FF_XBTUSD_270326",
    f"{API}/orderbook?symbol=FF_XBTUSD_270625",
    f"{API}/orderbook?symbol=FF_XBTUSD_271001",
    f"{C}/0/public/Depth?pair=ETHUSD&count=500",
    f"{API}/orderbook?symbol=FF_ETHUSD_270625",
    f"{VELAS}/spot/FF_XBTUSD_270326/{ENTREGA}",
    f"{VELAS}/spot/FF_XBTUSD_270625/{ENTREGA}",
    f"{VELAS}/spot/FF_XBTUSD_271001/{ENTREGA}",
    f"{VELAS}/spot/FF_ETHUSD_270625/{ENTREGA}",
]
DESDE = "1d?from=1803427200"  # thirty days before the 26th of March
DECIDE = [
    f"{API}/instruments",
    f"{API}/feeschedules",
    f"{VELAS}/trade/PF_ADAUSD/{DESDE}",
    f"{VELAS}/trade/PF_ETHUSD/{DESDE}",
    f"{VELAS}/trade/PF_WUSD/{DESDE}",
]
PAGA = [f"{API}/tickers"] + [f"{API}/orderbook?symbol=PF_{x}USD" for x in ("ADA", "ETH", "W")]


def test_an_hourly_toma_asks_for_what_the_design_says_and_keeps_every_byte(tmp_path):
    kraken = Kraken()
    linea, tardo = corre(tmp_path, "horaria", kraken)
    assert kraken.urls == HORARIA
    dicho = lee(tmp_path, linea)
    assert dicho[0] == {"toma": "horaria", "version": 1, "empezada": "2027-03-26T08:20:40.000000Z"}
    assert dicho[-1] == {"acabada": linea["acabada"], "fin": "entera"}
    assert [x["url"] for x in dicho[1:-1]] == HORARIA
    assert json.loads(dicho[1]["cuerpo"]) == TICKERS
    assert all(x["codigo"] == 200 and x["fecha"] == "hoy" for x in dicho[1:-1])
    for (t, _), x in zip(kraken.pedidas, dicho[1:-1], strict=True):
        pedida = datetime.fromisoformat(x["pedida"])
        assert abs((pedida - T0).total_seconds() - t) < 1e-3
        assert (datetime.fromisoformat(x["recibida"]) - pedida).total_seconds() == pytest.approx(
            0.05, abs=1e-5
        )
    assert indices(tmp_path) == [linea]
    assert (linea["peticiones"], linea["buenas"], linea["fin"]) == (11, 11, "entera")
    assert tardo < 5


def test_a_daily_toma_sees_no_book_until_a_minute_after_it_has_all_that_decides(tmp_path):
    kraken = Kraken()
    linea, _ = corre(tmp_path, "diaria", kraken, t0=T0.replace(hour=0, minute=3))
    assert kraken.urls == DECIDE + PAGA
    dicho = lee(tmp_path, linea)[1:-1]
    decide, paga = dicho[: len(DECIDE)], dicho[len(DECIDE) :]
    hueco = datetime.fromisoformat(paga[0]["pedida"]) - datetime.fromisoformat(
        decide[-1]["recibida"]
    )
    assert timedelta(seconds=60) <= hueco < timedelta(seconds=61)


def test_without_the_list_of_contracts_there_are_neither_candles_nor_books(tmp_path):
    kraken = Kraken({f"{API}/instruments": (200, b"{roto")})
    linea, tardo = corre(tmp_path, "diaria", kraken)
    assert kraken.urls == [f"{API}/instruments", f"{API}/feeschedules", f"{API}/tickers"]
    assert (linea["buenas"], linea["fin"]) == (2, "entera")
    assert tardo < 5


@settings(deadline=None, max_examples=60)
@given(
    tarda=st.lists(st.sampled_from([0.0, 0.01, 0.2, 0.4, 0.9, 7.0]), min_size=1, max_size=9),
    fallos=st.lists(st.sampled_from([None, None, httpx.ConnectError("x"), (404, b"")]), min_size=1),
    clase=st.sampled_from(["horaria", "diaria"]),
)
def test_there_are_three_questions_a_second_at_most_and_a_toma_ends_in_time(
    tmp_path_factory, tarda, fallos, clase
):
    veces = iter(range(10**6))
    kraken = Kraken(
        {"*": lambda: fallos[next(veces) % len(fallos)]},
        tarda=lambda _: tarda[len(kraken.pedidas) % len(tarda)],
    )
    raiz = tmp_path_factory.mktemp("toma")
    linea, tardo = corre(raiz, clase, kraken)
    cuando = [t for t, _ in kraken.pedidas]
    assert all(b - a >= 1.19 for a, b in zip(cuando, cuando[3:], strict=False))
    assert tardo <= captura.PLAZO[clase]
    assert len(lee(raiz, linea)) == linea["peticiones"] + 2 == len(cuando) + 2
    assert linea["fin"] in {"entera", "plazo"}


@pytest.mark.parametrize(
    "respuesta",
    [
        (429, b""),
        (200, b'{"error":["EAPI:Rate limit exceeded"]}'),
        (200, b'{"error":["EGeneral:Too many requests"]}'),
        (200, b'{"error":["EService: Throttled: 1806048240"]}'),
        (200, b'{"result":"error","error":"apiLimitExceeded"}'),
        (400, b'{"result":"error","error":"apiLimitExceeded"}'),
    ],
)
@pytest.mark.parametrize("donde", [0, 1, 6])
def test_a_refusal_ends_the_toma_and_what_there_was_is_kept(tmp_path, respuesta, donde):
    kraken = Kraken({HORARIA[donde]: respuesta})
    linea, _ = corre(tmp_path, "horaria", kraken)
    assert kraken.urls == HORARIA[: donde + 1]
    assert (linea["fin"], linea["buenas"]) == ("se_niega", donde)
    dicho = lee(tmp_path, linea)
    assert dicho[-2]["cuerpo"].encode() == respuesta[1]
    assert dicho[-1]["fin"] == "se_niega"


def test_an_error_that_is_not_a_refusal_is_written_and_the_rest_goes_on(tmp_path):
    desconocido = (200, b'{"error":["EQuery:Unknown asset pair"]}')
    kraken = Kraken({HORARIA[1]: desconocido, HORARIA[2]: (404, b"no")})
    linea, _ = corre(tmp_path, "horaria", kraken)
    assert kraken.urls == HORARIA
    assert (linea["fin"], linea["buenas"]) == ("entera", 10)
    assert [x["codigo"] for x in lee(tmp_path, linea)[1:5]] == [200, 200, 404, 200]


@pytest.mark.parametrize("primero", [httpx.ConnectError("x"), httpx.ReadTimeout("x"), (503, b"")])
def test_what_fails_is_asked_once_more_after_five_seconds(tmp_path, primero):
    kraken = Kraken({HORARIA[2]: [primero, {"a": 1}]})
    linea, _ = corre(tmp_path, "horaria", kraken)
    assert kraken.urls == [*HORARIA[:3], *HORARIA[2:]]
    assert 5 <= kraken.pedidas[3][0] - kraken.pedidas[2][0] < 5.5
    assert (linea["fin"], linea["buenas"], linea["peticiones"]) == ("entera", 11, 12)


def test_a_second_5xx_ends_the_toma_and_a_second_failure_on_the_way_does_not(tmp_path):
    una, otra = tmp_path / "una", tmp_path / "otra"
    una.mkdir()
    otra.mkdir()
    kraken = Kraken({HORARIA[2]: (502, b"")})
    linea, _ = corre(una, "horaria", kraken)
    assert kraken.urls == [*HORARIA[:3], HORARIA[2]] and linea["fin"] == "5xx"
    kraken = Kraken({HORARIA[2]: httpx.ConnectError("x")})
    linea, _ = corre(otra, "horaria", kraken)
    assert kraken.urls == [*HORARIA[:3], *HORARIA[2:]]
    assert (linea["fin"], linea["buenas"]) == ("entera", 10)
    fallos = [x.get("fallo") for x in lee(otra, linea)[3:6]]
    assert fallos == ["ConnectError", "ConnectError", None]


@pytest.mark.parametrize(
    "mala",
    [
        (200, b"x" * (captura.TOPE + 1)),
        (200, gzip.compress(b"{}"), {"content-encoding": "gzip"}),
        (200, b"{}", {"content-encoding": "br"}),  # it can be read, and it is not what it says
        (200, b"\xff\xfe"),
    ],
)
def test_an_answer_that_is_huge_compressed_or_not_text_is_not_kept(tmp_path, mala):
    linea, _ = corre(tmp_path, "horaria", Kraken({HORARIA[1]: mala}))
    dicho = lee(tmp_path, linea)
    assert "cuerpo" not in dicho[2] and dicho[2]["fallo"] in {"ValueError", "UnicodeDecodeError"}
    assert (linea["fin"], linea["buenas"]) == ("entera", 10)


@pytest.mark.parametrize("rara", [b"[" * 200_000, b"{", b"", b'{"a": NaN'])
def test_an_answer_that_cannot_be_read_is_kept_as_it_came_and_it_is_not_good(tmp_path, rara):
    linea, _ = corre(tmp_path, "horaria", Kraken({HORARIA[1]: (200, rara)}))
    assert lee(tmp_path, linea)[2]["cuerpo"].encode() == rara
    assert (linea["fin"], linea["buenas"]) == ("entera", 10)


def test_an_answer_that_never_ends_costs_its_time_and_no_more(tmp_path):
    kraken = Kraken(tarda=lambda url: 1e6 if url == HORARIA[1] else 0.05)
    linea, tardo = corre(tmp_path, "horaria", kraken)
    assert 25 <= tardo < 32  # ten seconds, five of waiting, and ten more
    assert (linea["fin"], linea["buenas"]) == ("entera", 10)
    kraken = Kraken(tarda=1e6)
    linea, tardo = corre(tmp_path, "horaria", kraken, t0=T0 + timedelta(hours=1))
    assert tardo <= 60 and (linea["buenas"], linea["fin"]) == (0, "plazo")


def test_a_redirection_is_not_followed(tmp_path):
    kraken = Kraken({HORARIA[1]: (302, b"", {"location": "https://otra.test/"})})
    linea, _ = corre(tmp_path, "horaria", kraken)
    assert kraken.urls == HORARIA and linea["buenas"] == 10


def test_with_the_disk_almost_full_nothing_is_asked(tmp_path):
    kraken = Kraken()
    with pytest.raises(OSError, match="libres"):
        corre(tmp_path, "horaria", kraken, libre=lambda _: captura.LIBRE - 1)
    assert not kraken.pedidas and not list(tmp_path.iterdir())


class Falla(FileOps):
    """Dies at the step number ``n``, half-way if it is a writing."""

    def __init__(self, n):
        self.n, self.pasos = n, 0

    def _paso(self):
        self.pasos += 1
        if self.pasos == self.n:
            raise OSError("corte")

    def write(self, path, data):
        try:
            self._paso()
        except OSError:
            super().write(path, data[: len(data) // 2])
            raise
        super().write(path, data)

    def fsync_file(self, path):
        self._paso()

    def rename(self, source, target):
        self._paso()
        super().rename(source, target)

    def fsync_directory(self, directory):
        self._paso()


def test_wherever_it_dies_a_toma_is_whole_or_it_is_not_there(tmp_path):
    pasos = 0
    for n in range(1, 30):
        raiz = tmp_path / str(n)
        raiz.mkdir()
        try:
            corre(raiz, "horaria", Kraken(), ops=Falla(n))
            pasos = n - 1
            break
        except OSError as error:
            assert "corte" in str(error)
        for entera in raiz.glob("*/*.gz"):
            assert abre(entera)[-1]["fin"] == "entera"
        for linea in indices(raiz):
            assert (raiz / linea["empezada"][:10] / linea["archivo"]).is_file()
            assert lee(raiz, linea)[-1]["fin"] == "entera"
        corre(raiz, "horaria", Kraken(), t0=T0 + timedelta(hours=1))  # the next one is as always
        assert lee(raiz, indices(raiz)[-1])[-1]["fin"] == "entera"
    assert pasos >= 6


def test_a_toma_is_of_the_day_it_began(tmp_path):
    linea, _ = corre(
        tmp_path, "horaria", Kraken(), t0=datetime(2027, 3, 26, 23, 59, 59, tzinfo=UTC)
    )
    assert linea["acabada"].startswith("2027-03-27")
    assert [x.name for x in tmp_path.iterdir()] == ["2027-03-26"]


@pytest.mark.parametrize(
    ("simbolo", "dia"),
    [
        ("FF_XBTUSD_270326", date(2027, 3, 26)),
        ("FF_ETHUSD_270625", date(2027, 6, 25)),
        ("FF_XBTUSD_270924", date(2027, 9, 24)),
        ("FF_XBTUSD_271231", date(2027, 12, 31)),
        ("FF_XBTUSD_270319", None),  # a Friday, and not the last one
        ("FF_XBTUSD_270327", None),
        ("FF_XBTUSD_270430", None),  # the last one of a month that is not of a quarter
        ("FF_XBTUSD_270631", None),
        ("FF_SOLUSD_270326", None),
        ("PF_XBTUSD", None),
    ],
)
def test_what_expires_with_a_quarter(simbolo, dia):
    assert captura.es_trimestral(simbolo) == dia


@pytest.mark.parametrize(
    ("ahora", "dia"),
    [
        ("2027-03-26T08:00:40", 25),
        ("2027-03-26T08:05:29", 25),
        ("2027-03-26T08:05:30", 26),
        ("2027-03-26T08:20:40", 26),
        ("2027-03-27T00:00:40", 26),
        ("2027-03-27T08:00:40", 26),
        ("2027-03-27T09:00:40", 27),
    ],
)
def test_the_minutes_of_a_delivery_are_the_last_ones_that_are_over(ahora, dia):
    desde, hasta = captura.minutos_de_entrega(datetime.fromisoformat(ahora).replace(tzinfo=UTC))
    assert desde == datetime(2027, 3, dia, 7, 25, tzinfo=UTC)
    assert hasta == datetime(2027, 3, dia, 8, 4, tzinfo=UTC)


@pytest.mark.parametrize("dicho", [None, [], "x", {"tickers": None}, {"tickers": [1, {}]}])
def test_a_list_that_is_not_one_has_nothing(dicho):
    assert captura.con_fecha(dicho, "XBT") == captura.perpetuos(dicho) == []


@pytest.mark.parametrize(("buenas", "codigo"), [(0, 1), (1, 0), (11, 0)])
def test_it_fails_only_if_nothing_came(tmp_path, monkeypatch, buenas, codigo):
    async def hecha(raiz, clase):
        assert (raiz, clase) == (tmp_path, "horaria")
        return {"fuente": clase, "fin": "entera", "peticiones": 11, "buenas": buenas}

    monkeypatch.setattr(captura, "_captura", hecha)
    monkeypatch.setattr(sys, "argv", ["x", "horaria", "--dir", str(tmp_path)])
    assert captura.main() == codigo
