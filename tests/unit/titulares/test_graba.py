"""The recorder of headlines (``02`` §11.1), against sources that answer what the test says."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from kbot.titulares import graba
from kbot.upload.durable import FileOps

T0 = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
RAIZ = Path(__file__).resolve().parents[3]


def lista(*nombres, cada=5):
    return graba.fuentes(
        {
            "fuentes": [
                {"nombre": n, "clase": "prensa", "cada_min": cada, "url": f"https://{n}.test/rss"}
                for n in nombres
            ]
        }
    )


class Red(httpx.AsyncBaseTransport):
    """What the test answers, with a body still to be read, as it comes from a real source."""

    def __init__(self, responde):
        self.responde = responde

    async def handle_async_request(self, peticion):
        r = self.responde(peticion)
        if asyncio.iscoroutine(r):
            r = await r
        if not isinstance(r.stream, httpx.ByteStream):
            return r
        cuerpo = b"".join(r.stream)
        return httpx.Response(r.status_code, headers=r.headers, stream=httpx.ByteStream(cuerpo))


class Mundo:
    """A clock that the test moves, and sources whose answer it sets."""

    def __init__(self, raiz):
        self.raiz, self.t, self.pedidos, self.di = raiz, T0, [], {}

    def responde(self, peticion):
        self.pedidos.append(peticion)
        algo = self.di[peticion.url.host.split(".")[0]]
        if isinstance(algo, Exception):
            raise algo
        return algo

    def ronda(self, fuentes, **mas):
        async def una():
            async with httpx.AsyncClient(transport=Red(self.responde)) as cliente:
                opciones = {"ahora": lambda: self.t, "libre": lambda _: 10**12} | mas
                return await graba.ronda(self.raiz, fuentes, cliente, **opciones)

        return asyncio.run(una())

    def lineas(self):
        return [
            json.loads(x)
            for f in sorted(self.raiz.glob("*/indice.jsonl"))
            for x in f.read_text(encoding="utf-8").splitlines()
        ]

    def archivos(self):
        return [gzip.decompress(f.read_bytes()) for f in sorted(self.raiz.glob("*/*.gz"))]


@pytest.fixture
def mundo(tmp_path):
    return Mundo(tmp_path)


def test_the_answer_is_kept_as_it_came_with_its_instants(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"<rss>\xff no es xml")
    assert mundo.ronda(lista("a")) == (1, 0)
    (linea,) = mundo.lineas()
    assert mundo.archivos() == [b"<rss>\xff no es xml"]
    assert (linea["codigo"], linea["bytes"], linea["fuente"]) == (200, 16, "a")
    assert linea["pedida"] == linea["recibida"] == "2026-12-31T23:50:00.000000Z"
    assert (mundo.raiz / "2026-12-31" / linea["archivo"]).is_file()


def test_an_equal_answer_leaves_its_line_and_no_other_file(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    mundo.ronda(lista("a"))
    mundo.t += timedelta(minutes=5)
    mundo.ronda(lista("a"))
    assert len(mundo.archivos()) == 1
    assert ["archivo" in x for x in mundo.lineas()] == [True, False]


def test_it_asks_only_for_what_changed(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno", headers={"etag": '"x"'})
    mundo.ronda(lista("a"))
    mundo.t += timedelta(minutes=5)
    mundo.di["a"] = httpx.Response(304)
    assert mundo.ronda(lista("a")) == (1, 0)
    assert mundo.pedidos[1].headers["if-none-match"] == '"x"'
    primera, segunda = mundo.lineas()
    assert (segunda["codigo"], segunda["sha256"]) == (304, primera["sha256"])


def test_a_not_modified_that_nobody_asked_for_is_a_failure(mundo):
    mundo.di["a"] = httpx.Response(304)
    assert mundo.ronda(lista("a")) == (1, 1)


def test_nothing_is_asked_before_its_time(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    mundo.ronda(lista("a", cada=30))
    mundo.t += timedelta(minutes=29)
    assert mundo.ronda(lista("a", cada=30)) == (0, 0)
    mundo.t += timedelta(minutes=1)
    assert mundo.ronda(lista("a", cada=30)) == (1, 0)


def test_a_failure_leaves_its_line_and_does_not_stop_the_others(mundo):
    mundo.di |= {"a": httpx.ConnectError("no"), "b": httpx.Response(200, content=b"b")}
    assert mundo.ronda(lista("a", "b")) == (2, 1)
    assert {x["fuente"]: x.get("fallo") for x in mundo.lineas()} == {"a": "ConnectError", "b": None}
    assert mundo.archivos() == [b"b"]


def test_after_failures_it_waits_longer_and_after_a_good_answer_it_forgets(mundo):
    mundo.di["a"] = httpx.Response(500)
    esperas = []
    for _ in range(8):
        mundo.ronda(lista("a"))
        estado = json.loads((mundo.raiz / "estado.json").read_text(encoding="utf-8"))["a"]
        siguiente = datetime.fromisoformat(estado["siguiente"])
        esperas.append((siguiente - mundo.t) // timedelta(minutes=1))
        mundo.t = siguiente
    assert esperas == [10, 20, 40, 80, 160, 320, 360, 360]
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    mundo.ronda(lista("a"))
    mundo.t += timedelta(minutes=5)
    assert mundo.ronda(lista("a")) == (1, 0)


@pytest.mark.parametrize(
    ("pedido", "hasta"),
    [
        ("7200", timedelta(hours=2)),
        ("999999999", timedelta(days=1)),
        ("9" * 40, None),
        ("Fri, 01 Jan 2027 00:50:00 GMT", timedelta(hours=1)),
        ("Fri, 01 Jan 2055 00:50:00 GMT", timedelta(days=1)),
        ("²", None),
        ("mañana", None),
        (None, None),
    ],
)
def test_what_the_source_asks_counts_from_its_answer_and_within_a_day(pedido, hasta):
    assert graba.no_antes(pedido, T0) == (None if hasta is None else T0 + hasta)


@pytest.mark.parametrize(("segundos", "pregunta"), [(3570, 0), (3606, 0), (3607, 1)])
def test_the_slack_of_the_timer_does_not_bring_forward_what_the_source_asked(
    mundo, segundos, pregunta
):
    def tarda(peticion):
        mundo.t += timedelta(seconds=7)  # its hour begins when the answer arrives
        return httpx.Response(429, headers={"retry-after": "3600"})

    mundo.responde = tarda
    mundo.ronda(lista("a"))
    mundo.t = T0 + timedelta(seconds=segundos)
    assert mundo.ronda(lista("a"))[0] == pregunta


def test_a_clock_that_goes_back_does_not_write_over_what_was_kept(mundo):
    textos = [b"primera", b"segunda", b"tercera"]
    for texto, dias in zip(textos, (0, 30, 0), strict=True):
        mundo.t = T0 + timedelta(days=dias)
        mundo.di["a"] = httpx.Response(200, content=texto)
        assert mundo.ronda(lista("a")) == (1, 0)
    assert sorted(mundo.archivos()) == sorted(textos)
    for indice in mundo.raiz.glob("*/indice.jsonl"):
        for x in indice.read_text(encoding="utf-8").splitlines():
            linea = json.loads(x)
            cuerpo = gzip.decompress((indice.parent / linea["archivo"]).read_bytes())
            assert hashlib.sha256(cuerpo).hexdigest() == linea["sha256"]


@pytest.mark.parametrize("roto", [b"", b"no es gzip", gzip.compress(b"otra cosa")])
def test_a_damaged_answer_stays_and_the_good_one_goes_beside_it(tmp_path, roto):
    ops = Falla(0)
    nombre = graba.guarda(tmp_path, "a", b"uno", ops)
    assert nombre == f"a_{hashlib.sha256(b'uno').hexdigest()}.gz"
    assert graba.guarda(tmp_path, "a", b"uno", ops) == nombre
    (tmp_path / nombre).write_bytes(roto)
    otro = graba.guarda(tmp_path, "a", b"uno", ops)
    assert otro != nombre
    assert (tmp_path / nombre).read_bytes() == roto
    assert gzip.decompress((tmp_path / otro).read_bytes()) == b"uno"


class Gotea(httpx.AsyncByteStream):
    """A byte now and then: never idle for long, and never done."""

    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.02)
            yield b"x"


@pytest.mark.parametrize("donde", ["cuerpo", "cabeceras"])
def test_a_source_that_drips_costs_its_deadline_and_the_others_are_kept(mundo, monkeypatch, donde):
    monkeypatch.setattr(graba, "PLAZO", 0.2)

    async def responde(peticion):
        if peticion.url.host != "a.test":
            return httpx.Response(200, content=b"b")
        if donde == "cabeceras":
            await asyncio.sleep(60)
        return httpx.Response(200, stream=Gotea())

    mundo.responde = responde
    assert asyncio.run(asyncio.wait_for(_ronda(mundo, lista("a", "b")), 5)) == (2, 1)
    fallos = {x["fuente"]: x.get("fallo") for x in mundo.lineas()}
    assert fallos == {"a": "TimeoutError", "b": None}


async def _ronda(mundo, fuentes):
    async with httpx.AsyncClient(transport=Red(mundo.responde)) as cliente:
        return await graba.ronda(mundo.raiz, fuentes, cliente, libre=lambda _: 10**12)


def test_the_longest_list_fits_in_the_time_of_the_unit():
    vueltas = -(-graba.MAS_FUENTES // graba.A_LA_VEZ)
    assert vueltas * graba.PLAZO <= 200  # TimeoutStartSec is 240
    muchas = [f"f{n}" for n in range(graba.MAS_FUENTES + 1)]
    assert len(lista(*muchas[:-1])) == graba.MAS_FUENTES
    with pytest.raises(graba.FuentesError):
        lista(*muchas)


def test_a_compressed_answer_is_refused(mundo):
    mundo.di["a"] = httpx.Response(
        200, content=gzip.compress(b"uno"), headers={"content-encoding": "gzip"}
    )
    assert mundo.ronda(lista("a")) == (1, 1)
    assert mundo.pedidos[0].headers["accept-encoding"] == "identity"


def test_a_redirection_is_not_followed(mundo):
    mundo.di["a"] = httpx.Response(302, headers={"location": "https://b.test/"})
    assert mundo.ronda(lista("a")) == (1, 1)
    assert len(mundo.pedidos) == 1


def test_a_huge_answer_is_not_kept(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"x" * (graba.TOPE + 1))
    assert mundo.ronda(lista("a")) == (1, 1)
    assert mundo.archivos() == []


def test_with_the_disk_nearly_full_nothing_is_asked(mundo):
    with pytest.raises(OSError, match="libres"):
        mundo.ronda(lista("a"), libre=lambda _: graba.LIBRE - 1)
    assert mundo.pedidos == []


@pytest.mark.parametrize("estado", ["{", "[]", '{"a": 3}', '{"a": {"url": "https://a.test/rss"}}'])
def test_a_damaged_state_asks_everything_again(mundo, estado):
    (mundo.raiz / "estado.json").write_text(estado, encoding="utf-8")
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    assert mundo.ronda(lista("a")) == (1, 0)


def test_a_new_address_forgets_what_the_old_one_said(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno", headers={"etag": '"x"'})
    mundo.ronda(lista("a"))
    otra = [graba.Fuente("a", "prensa", timedelta(minutes=5), "https://a.test/otra")]
    assert mundo.ronda(otra) == (1, 0)
    assert "if-none-match" not in mundo.pedidos[1].headers


def test_a_clock_that_went_back_does_not_silence_a_source(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    mundo.ronda(lista("a"))
    mundo.t -= timedelta(days=30)
    assert mundo.ronda(lista("a")) == (1, 0)


def test_a_cut_line_stays_apart(mundo):
    mundo.di["a"] = httpx.Response(200, content=b"uno")
    (mundo.raiz / "2026-12-31").mkdir()
    (mundo.raiz / "2026-12-31" / "indice.jsonl").write_bytes(b'{"fuente": "a", "ped')
    mundo.ronda(lista("a"))
    partes = (mundo.raiz / "2026-12-31" / "indice.jsonl").read_bytes().split(b"\n")
    assert partes[0] == b'{"fuente": "a", "ped' and json.loads(partes[1])["codigo"] == 200


class Falla(FileOps):
    """Fails at the step number ``n``, and counts them."""

    def __init__(self, n):
        self.n, self.pasos = n, 0

    def _paso(self):
        self.pasos += 1
        if self.pasos == self.n:
            raise OSError("corte")

    def write(self, path, data):
        self._paso()
        super().write(path, data)

    def fsync_file(self, path):
        self._paso()
        super().fsync_file(path)

    def rename(self, source, target):
        self._paso()
        super().rename(source, target)

    def fsync_directory(self, directory):
        self._paso()  # Windows cannot open a folder to assure it


def test_wherever_it_dies_no_line_lacks_its_answer_and_the_next_round_has_it(tmp_path):
    entera = Falla(0)
    for n in range(1, 40):
        raiz = tmp_path / str(n)
        raiz.mkdir()
        mundo = Mundo(raiz)
        mundo.di["a"] = httpx.Response(200, content=b"uno")
        ops = Falla(n)
        try:
            mundo.ronda(lista("a"), ops=ops)
            entera = ops
            break
        except Exception as error:
            assert "corte" in str(error)
        for linea in mundo.lineas():
            assert (raiz / "2026-12-31" / linea["archivo"]).is_file()
        mundo.t += timedelta(minutes=5)
        mundo.ronda(lista("a"), ops=Falla(0))
        assert b"uno" in mundo.archivos()
        assert mundo.lineas()[-1]["codigo"] == 200
    assert entera.pasos >= 10  # the answer, its line and the state


def test_the_real_list_is_accepted():
    datos = json.loads((RAIZ / "config" / "titulares.json").read_text(encoding="utf-8"))
    assert {f.clase for f in graba.fuentes(datos)} == graba.CLASES


@pytest.mark.parametrize(
    "cambio",
    [
        {"url": "http://a.test/"},
        {"url": "https://yo:clave@a.test/"},
        {"url": "https:///rss"},
        {"nombre": "../a"},
        {"clase": "rumor"},
        {"cada_min": 1},
        {"cada_min": "5"},
    ],
)
def test_a_bad_source_is_refused(cambio):
    buena = {"nombre": "a_b", "clase": "prensa", "cada_min": 5, "url": "https://a.test/"}
    assert len(graba.fuentes({"fuentes": [buena]})) == 1
    with pytest.raises(graba.FuentesError):
        graba.fuentes({"fuentes": [buena | cambio]})


@pytest.mark.parametrize("datos", [{}, [], {"fuentes": []}, None])
def test_a_list_without_sources_is_refused(datos):
    with pytest.raises(graba.FuentesError):
        graba.fuentes(datos)
