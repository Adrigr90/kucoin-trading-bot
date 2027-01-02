"""The requests to Telegram (``02`` §13.3.5 and §13.3.6): all of them go through here.

**The key goes in the address of each one.** So of what fails only its class and its code are
told, never the address nor the text of the error, and the registers of the library are off."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from kbot.avisos.buzon import MalConfigurado
from kbot.avisos.plazo import en_plazo

API: Final = "https://api.telegram.org"
PLAZO: Final = 10.0  # seconds for a whole request, from looking for the address to the last byte
RITMO: Final = 1.1  # seconds from one request to the next: one a second in a chat is the most
SIN_DECIR: Final = 60  # seconds to wait if it says that there are too many and not how long
CLAVE: Final = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{30,64}")
CHAT: Final = re.compile(r"[0-9]{1,19}")  # a private one is a positive number of 64 bits


@dataclass(frozen=True, slots=True)
class Dicho:
    """What Telegram said. ``codigo``: 200, its error, or None if it said nothing that is known
    to be its own; ``espera``: seconds before asking anything else."""

    codigo: int | None
    resultado: Any = None
    espera: int | None = None
    motivo: str = ""  # without the key: a class of error, or nothing

    @property
    def aceptado(self) -> bool:
        return self.codigo == 200

    @property
    def nada(self) -> bool:
        """It may have arrived, or not."""
        return self.codigo is None or self.codigo >= 500


def calla_la_libreria() -> None:
    """Its registers write the address of each request."""
    for name in ("httpx", "httpcore"):
        quiet = logging.getLogger(name)
        quiet.setLevel(logging.CRITICAL + 1)
        quiet.propagate = False


def cliente() -> httpx.Client:
    """Without proxies of the environment and without following redirections: the address only
    goes where it says."""
    calla_la_libreria()
    return httpx.Client(trust_env=False, follow_redirects=False, timeout=PLAZO)


def direccion(said: str | None) -> str:
    """That of Telegram. Another one is only for a test, in this machine."""
    if said is None:
        return API
    parts = urlsplit(said)
    if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost"):
        raise MalConfigurado("la dirección de prueba no es de esta máquina")
    return said.rstrip("/")


@dataclass(slots=True)
class Telegram:
    clave: str = field(repr=False)
    abre: Callable[[], httpx.Client] = field(default=cliente, repr=False)
    api: str = API
    duerme: Callable[[float], None] = time.sleep
    reloj: Callable[[], float] = time.monotonic
    hechas: int = 0  # requests
    _http: httpx.Client | None = field(default=None, repr=False)
    _libre: float | None = None  # from when the next one may begin

    def __post_init__(self) -> None:
        if not CLAVE.fullmatch(self.clave):
            raise MalConfigurado("la clave no tiene la forma de una clave de Telegram")

    def turno(self) -> None:
        """Waits until another request may begin."""
        if self._libre is not None and self.reloj() < self._libre:
            self.duerme(self._libre - self.reloj())

    def pide(self, metodo: str, plazo: float = PLAZO, **campos: Any) -> Dicho:
        """One request, in its turn, that ends in ``plazo`` whatever happens: the time limits of
        the library are for each part of it, and there is none for finding the address."""
        self.turno()
        self.hechas += 1
        http = self._http = self._http or self.abre()

        def ask() -> Dicho:
            return _dicho(
                http.post(f"{self.api}/bot{self.clave}/{metodo}", json=campos, timeout=plazo)
            )

        try:
            said = en_plazo(plazo, ask)
        except Exception as error:  # its text has the address
            said = Dicho(None, motivo=type(error).__name__)
            self._http = None  # one that hangs may still be busy
        self._libre = self.reloj() + RITMO
        return said


def _dicho(answer: httpx.Response) -> Dicho:
    try:
        said = answer.json()
    except ValueError:
        said = None
    if not isinstance(said, dict) or not isinstance(said.get("ok"), bool):
        # Not of Telegram: what is in between. A refusal without words is still one.
        code = answer.status_code if answer.status_code >= 300 else None
        said = {}
    elif said["ok"] and answer.status_code == 200:
        return Dicho(200, said.get("result"))
    else:
        code = said.get("error_code", answer.status_code)
        code = code if isinstance(code, int) and code >= 300 else None
    if code != 429:
        return Dicho(code)
    given = said.get("parameters")
    wait = given.get("retry_after") if isinstance(given, dict) else None
    fits = isinstance(wait, int) and wait >= 0
    return Dicho(429, espera=wait if fits else SIN_DECIR)


__all__ = ["API", "CHAT", "CLAVE", "PLAZO", "RITMO", "Dicho", "Telegram",
           "calla_la_libreria", "cliente", "direccion"]  # fmt: skip
