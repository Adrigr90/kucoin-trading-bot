"""Which chat is the owner's (``02`` §13.3.6): nobody writes it, it is shown.

The server shows a number of six figures, at random, to whoever is installing this. The private
chat where that number arrives is the owner's. It is the only time that what is written to the bot
is read, and nothing that was there before counts, neither as the number nor as an attempt."""

from __future__ import annotations

import hmac
import re
import secrets
from collections.abc import Callable
from typing import Any, Final

from kbot.avisos.telegram import CHAT, PLAZO, Dicho, Telegram

CIFRAS: Final = 6
ESPERA_S: Final = 600.0  # from showing the number: what is read at this second is late
INTENTOS: Final = 5  # numbers that are not it
SONDEO_S: Final = 20  # that Telegram keeps a question open when there is nothing new

BIENVENIDA: Final = (
    "🟢 Listo. A partir de ahora te aviso aquí de lo que pase con el bot.\n\n"
    "Este chat solo cuenta cosas. Nunca te mandará un enlace, ni te pedirá claves, dinero o"
    " permisos. Si un mensaje lo hace, no es de kbot: no lo toques y díselo a Claude."
)


class SinPareja(Exception):
    """There is no chat, and why, in words for the owner."""


def numero() -> str:
    return f"{secrets.randbelow(10**CIFRAS):0{CIFRAS}d}"


def empareja(telegram: Telegram, ensena: Callable[[str], None], clave: str | None = None) -> int:
    """The private chat where the number arrives. ``ensena`` shows a line to the owner."""
    me = _seguro(telegram, telegram.pide("getMe"))
    name = me.get("username") if isinstance(me, dict) else None
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]{4,40}", name):
        raise SinPareja("Telegram no dice cómo se llama el bot.")
    after = _ultimo(telegram)
    number, wrong, ends = clave or numero(), 0, telegram.reloj() + ESPERA_S
    ensena(f"Abre Telegram, busca @{name}, pulsa Iniciar y escríbele este número: {number}")
    ensena("Espero 10 minutos.")
    while True:
        telegram.turno()  # the wait for the turn counts too
        left = ends - telegram.reloj()
        if left <= 0:
            raise SinPareja("No ha llegado el número en 10 minutos. Empieza otra vez.")
        open_s = int(min(left, SONDEO_S))
        said = telegram.pide(
            "getUpdates", plazo=min(left, open_s + PLAZO), offset=after, timeout=open_s,
            allowed_updates=["message"],
        )  # fmt: skip
        if said.espera is not None:
            telegram.duerme(min(said.espera, max(ends - telegram.reloj(), 0)))
            continue
        if said.nada:
            continue
        for update in _seguro(telegram, said) or []:
            if telegram.reloj() >= ends:
                break  # late: what is read from then on does not count (F7E1-09)
            after = max(after, int(update["update_id"]) + 1)
            chat, text = _mensaje(update)
            if chat is None or not re.search(r"[0-9]", text):
                continue  # «/start», or somebody that is not alone with the bot
            if hmac.compare_digest(re.sub(r"\s", "", text).encode(), number.encode()):
                telegram.pide("getUpdates", offset=after, timeout=0, limit=1)  # those are read
                return chat
            wrong += 1
            ensena(f"Ha llegado un número que no es ({wrong} de {INTENTOS}).")
            if wrong >= INTENTOS:
                raise SinPareja("Demasiados números que no son. Empieza otra vez.")


def saluda(telegram: Telegram, chat: int) -> None:
    """The first message, which says what will never come (``02`` §13.3.4)."""
    _seguro(telegram, telegram.pide("sendMessage", chat_id=chat, text=BIENVENIDA))


def _ultimo(telegram: Telegram) -> int:
    """The number after the last thing that was written to the bot: with a negative one Telegram
    gives the last, and forgets those before."""
    last = _seguro(telegram, telegram.pide("getUpdates", offset=-1, timeout=0)) or []
    return max((int(update["update_id"]) + 1 for update in last), default=0)


def _mensaje(update: Any) -> tuple[int | None, str]:
    """The private chat of a person, and what they wrote."""
    message = update.get("message")
    if not isinstance(message, dict):
        return None, ""
    chat, who, text = message.get("chat") or {}, message.get("from") or {}, message.get("text")
    alone = chat.get("type") == "private" and who.get("is_bot") is False
    if not alone or not isinstance(text, str) or not CHAT.fullmatch(str(chat.get("id"))):
        return None, ""
    return int(chat["id"]), text


def _seguro(telegram: Telegram, said: Dicho) -> Any:
    if said.aceptado:
        return said.resultado
    if said.codigo in (401, 404):
        raise SinPareja("Telegram no reconoce la clave. Cópiala otra vez de BotFather.")
    if said.codigo == 409:
        raise SinPareja("Otro programa está leyendo los mensajes de este bot.")
    raise SinPareja(f"Telegram no contesta bien ({said.codigo or said.motivo}). Prueba otra vez.")


__all__ = ["BIENVENIDA", "ESPERA_S", "INTENTOS", "SinPareja", "empareja", "numero", "saluda"]
