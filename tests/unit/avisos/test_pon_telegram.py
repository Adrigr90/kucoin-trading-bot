"""The owner's tool that gives the key to the server (``02`` §13.3.6): the key goes by the input of
the other program, and nowhere else (AV4)."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterator

import pytest

from kbot.avisos import telegram
from tools import pon_telegram

from .apoyo import CLAVE

# What the server does here: it says how long its input is, and whether the key is in its words or
# in its environment.
SERVIDOR = """
import hashlib, os, sys
given = sys.stdin.buffer.read()
print("huella", hashlib.sha256(given).hexdigest())
print("argumentos", given.decode() in " ".join(sys.argv))
print("entorno", any(given.decode() in value for value in os.environ.values()))
sys.stdout.flush()
sys.stderr.buffer.write("Escríbele este número: 123456\\n".encode())
sys.exit(3)
"""


def test_the_tool_knows_a_key_as_the_program_does() -> None:
    assert pon_telegram.CLAVE.pattern == telegram.CLAVE.pattern


def test_the_key_goes_by_the_input_and_what_the_server_says_is_shown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = pon_telegram.manda(CLAVE, [sys.executable, "-c", SERVIDOR])
    said = capsys.readouterr().out.splitlines()
    assert code == 3
    assert said == [
        f"huella {hashlib.sha256(CLAVE.encode()).hexdigest()}",
        "argumentos False",
        "entorno False",
        "Escríbele este número: 123456",
    ]


def test_a_server_that_does_not_answer_is_not_an_error_of_this_program(
    capsys: pytest.CaptureFixture[str],
) -> None:
    ends = "import sys; print('sin conexión'.encode().decode('latin-1')); sys.exit(255)"
    assert pon_telegram.manda(CLAVE * 2000, [sys.executable, "-c", ends]) == 255
    assert CLAVE not in capsys.readouterr().out


def respuestas(*given: str) -> Iterator[str]:
    yield from given
    raise AssertionError("asked once too often")


def test_what_is_not_a_key_is_asked_again_and_is_not_shown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    given = respuestas("mi clave", "123:corta", f"  {CLAVE}\n")
    assert pon_telegram.pide_la_clave(lambda _: next(given)) == CLAVE
    given = respuestas(*["otra cosa"] * pon_telegram.INTENTOS)
    assert pon_telegram.pide_la_clave(lambda _: next(given)) is None
    said = capsys.readouterr().out
    for word in (CLAVE, "mi clave", "123:corta", "otra cosa"):
        assert word not in said


@pytest.fixture
def mandado(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    sent: list[tuple[str, list[str]]] = []

    def manda(key: str, order: list[str]) -> int:
        sent.append((key, order))
        return 0

    monkeypatch.setattr(pon_telegram, "manda", manda)
    monkeypatch.setattr(pon_telegram, "pide_la_clave", lambda: CLAVE)
    return sent


def test_it_runs_the_script_of_the_server_without_the_key_in_the_order(
    mandado: list[tuple[str, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    assert pon_telegram.main([]) == 0
    ((key, order),) = mandado
    assert key == CLAVE
    assert order[-2:] == [pon_telegram.SERVIDOR, pon_telegram.ORDEN]
    assert CLAVE not in " ".join(order)


def test_without_a_window_of_the_owner_it_does_not_ask(
    mandado: list[tuple[str, list[str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert pon_telegram.main([]) == 2
    assert mandado == []
