"""The requests to Telegram (``02`` §13.3.5 and §13.3.6): what each answer is, how long one may
last, the pace, and that the key comes out nowhere (AV4)."""

from __future__ import annotations

import logging
import socket
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise

import httpx
import pytest

from kbot.avisos import telegram
from kbot.avisos.buzon import MalConfigurado
from kbot.avisos.telegram import RITMO, SIN_DECIR, Telegram, direccion

from .apoyo import CHAT, CLAVE, Reloj, TelegramFalso, espera, mal

SECRETO = CLAVE.partition(":")[2]


def uno(answer, **more) -> telegram.Dicho:
    fake = TelegramFalso(Reloj(), lambda asked: answer)
    return fake.cliente().pide("sendMessage", chat_id=CHAT, text="hola", **more)


CUERPO_RARO = [
    httpx.Response(200, text="<html>entre en la red del hotel</html>"),
    httpx.Response(200, json=[1, 2]),
    httpx.Response(200, json={"ok": "true", "result": 1}),
    httpx.Response(200, json={"result": 1}),
    httpx.Response(200, content=b"\xff\xfe\x00"),
    httpx.Response(200, json={"ok": False}),
]


@pytest.mark.parametrize("answer", CUERPO_RARO)
def test_what_is_not_an_answer_of_telegram_is_none(answer):
    said = uno(answer)
    assert said.nada and not said.aceptado and said.codigo is None


@pytest.mark.parametrize("code", [400, 401, 403, 404, 409, 420, 500, 502, 504])
@pytest.mark.parametrize("words", [True, False])
def test_a_refusal_is_its_code_with_its_words_or_without_them(code, words):
    said = uno(mal(code) if words else httpx.Response(code, text="<html>"))
    assert said.codigo == code and not said.aceptado
    assert said.nada == (code >= 500)
    assert said.espera is None


@pytest.mark.parametrize(
    ("answer", "seconds"),
    [
        (espera(37), 37),
        (espera(0), 0),
        (mal(429), SIN_DECIR),
        (mal(429, parameters={"retry_after": "pronto"}), SIN_DECIR),
        (mal(429, parameters={"retry_after": -5}), SIN_DECIR),
        (mal(429, parameters=[1]), SIN_DECIR),
        (httpx.Response(429, text="<html>"), SIN_DECIR),
    ],
)
def test_too_many_says_how_long_to_wait(answer, seconds):
    said = uno(answer)
    assert said.codigo == 429 and said.espera == seconds and not said.nada


def test_a_redirection_is_not_followed():
    """The address has the key: it goes to Telegram and to nobody else."""
    fake = TelegramFalso(
        Reloj(), lambda asked: httpx.Response(302, headers={"location": "http://x"})
    )
    said = fake.cliente().pide("getMe")
    assert said.codigo == 302 and len(fake.peticiones) == 1
    real = telegram.cliente()
    assert real.follow_redirects is False and real._trust_env is False
    assert real.timeout == httpx.Timeout(telegram.PLAZO)
    real.close()


def test_the_pace_is_kept_between_the_end_of_one_and_the_next():
    clock = Reloj()
    fake = TelegramFalso(clock)
    client = fake.cliente()
    for n in range(6):
        client.pide("sendMessage", text=str(n))
        clock.pasa(0.3 * n)
    starts = [p.at for p in fake.peticiones]
    assert all(b - a >= RITMO + fake.tarda - 1e-6 for a, b in pairwise(starts))


def test_one_that_hangs_ends_when_it_says():
    """For the whole request: the limits of the library are for each part, and the search of the
    address has none."""
    free = threading.Event()

    def hangs(request):
        free.wait(20)
        return httpx.Response(200, json={"ok": True, "result": 1})

    clients = []

    def opens():
        clients.append(httpx.Client(transport=httpx.MockTransport(hangs)))
        return clients[-1]

    client = Telegram(CLAVE, abre=opens, duerme=lambda s: None)
    begins = time.monotonic()
    said = client.pide("getMe", plazo=0.3)
    assert time.monotonic() - begins < 3
    assert said.codigo is None and said.motivo == "TimeoutError"
    free.set()
    client.pide("getMe", plazo=5)
    assert len(clients) == 2  # the one that hung is not used again


@pytest.mark.parametrize(
    "key",
    ["", "x", CLAVE + " ", CLAVE + "\n", "12345:" + "a" * 35, "123456789:" + "a" * 29,
     "123456789:" + "a" * 34 + "/", "123456789:" + "ñ" * 35],
)  # fmt: skip
def test_what_is_not_a_key_is_refused_without_saying_it(key):
    with pytest.raises(MalConfigurado) as refused:
        Telegram(key)
    assert key not in str(refused.value) or not key


@pytest.mark.parametrize(
    "said",
    ["https://api.telegram.org.otro.com", "http://10.0.0.1:80", "https://127.0.0.1", "127.0.0.1",
     "http://127.0.0.1.otro.com", "http://otro.com/127.0.0.1", "http://localhost@otro.com", ""],
)  # fmt: skip
def test_another_address_is_only_of_this_machine(said):
    with pytest.raises(MalConfigurado):
        direccion(said)


def test_the_address_is_telegrams_if_nobody_says_another_one():
    assert direccion(None) == "https://api.telegram.org"
    assert direccion("http://127.0.0.1:8081/") == "http://127.0.0.1:8081"


# -- AV4 -------------------------------------------------------------------------------------------

REQUEST = httpx.Request("POST", f"https://api.telegram.org/bot{CLAVE}/sendMessage")
FALLOS = [
    kind(f"no va https://api.telegram.org/bot{CLAVE}/sendMessage", request=REQUEST)
    for kind in (
        httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout,
        httpx.PoolTimeout, httpx.ReadError, httpx.WriteError, httpx.CloseError, httpx.ProxyError,
        httpx.LocalProtocolError, httpx.RemoteProtocolError, httpx.UnsupportedProtocol,
        httpx.DecodingError, httpx.TooManyRedirects,
    )
] + [
    httpx.InvalidURL(f"{CLAVE}"), socket.gaierror(-2, CLAVE), OSError(CLAVE), ValueError(CLAVE),
    RuntimeError(CLAVE), UnicodeError(CLAVE), RecursionError(CLAVE),
]  # fmt: skip


@pytest.mark.parametrize("fails", FALLOS, ids=lambda e: type(e).__name__)
def test_a_failure_says_its_class_and_never_the_key(fails, caplog, capfd):
    """With every register as loud as it goes."""
    caplog.set_level(logging.NOTSET)
    for name in ("", "httpx", "httpcore", "httpcore.http11", "httpcore.connection", "asyncio"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    telegram.calla_la_libreria()
    said = uno(fails)
    assert said.codigo is None and said.motivo == type(fails).__name__
    out, err = capfd.readouterr()
    assert SECRETO not in out + err + caplog.text + repr(said)


def test_the_library_writes_the_address_when_nobody_silences_it(caplog):
    """That there is something to silence: otherwise the test above would prove nothing."""
    for name in ("httpx", "httpcore"):
        loud = logging.getLogger(name)
        loud.setLevel(logging.NOTSET)
        loud.propagate = True
    with caplog.at_level(logging.DEBUG):
        assert uno(mal(400)).codigo == 400
    assert SECRETO in caplog.text
    telegram.calla_la_libreria()
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        uno(mal(400))
    assert SECRETO not in caplog.text


class Contesta(BaseHTTPRequestHandler):
    """What Telegram would say, from this machine."""

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["content-length"]))
        said = b'{"ok": true, "result": {"id": 1}}'
        self.send_response(200)
        self.send_header("content-length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def log_message(self, *said: object) -> None:
        """It would write the address, which is not what is looked at here."""


def test_the_client_that_goes_out_writes_no_address_from_the_first_request(caplog, capfd):
    """Nobody has to remember to silence the library: whoever opens the client does it."""
    for name in ("httpx", "httpcore"):
        loud = logging.getLogger(name)
        loud.setLevel(logging.NOTSET)
        loud.propagate = True
    with ThreadingHTTPServer(("127.0.0.1", 0), Contesta) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        client = Telegram(CLAVE, api=direccion(f"http://127.0.0.1:{server.server_port}"))
        with caplog.at_level(logging.DEBUG):
            assert client.pide("getMe").resultado == {"id": 1}
        client._http.close()
        server.shutdown()
    out, err = capfd.readouterr()
    assert SECRETO not in out + err + caplog.text


def test_the_client_does_not_say_its_key_when_it_is_printed():
    client = TelegramFalso(Reloj()).cliente()
    client.pide("getMe")
    assert SECRETO not in repr(client) + str(client)


def test_nor_does_the_trace_of_an_error_of_ours():
    """What Python writes of an exception that nobody catches has the lines, not the values."""

    def breaks():
        raise AssertionError("fallo nuestro")

    client = Telegram(CLAVE, abre=breaks, duerme=lambda s: None)
    with pytest.raises(AssertionError) as failed:
        client.pide("getMe")
    assert SECRETO not in "".join(traceback.format_exception(failed.value))
