"""Which chat is the owner's (``02`` §13.3.6): the one where the number that the server shows
arrives. Nothing that was there before counts, nor what is read from the second 600 on, and nobody
gets more than five attempts."""

from __future__ import annotations

import re
from itertools import pairwise

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.avisos import empareja
from kbot.avisos.empareja import INTENTOS, SinPareja
from kbot.avisos.telegram import RITMO
from kbot.avisos.temas import MARCAS
from kbot.avisos.textos import sin_enlaces

from .apoyo import CHAT, CLAVE, Reloj, TelegramFalso, bien, espera, mal

NUMERO = "042713"
LIMITE = 600.0  # the ten minutes of §13.3.6: not what the program says that they are


def mensaje(n: int, text: object, chat: int = CHAT, kind: str = "private", bot: bool = False):
    who = {"id": chat, "is_bot": bot, "first_name": "Alguien"}
    return {"update_id": n, "message": {
        "message_id": n, "from": who, "chat": {"id": chat, "type": kind}, "text": text,
    }}  # fmt: skip


class Bandeja:
    """What people write to the bot: Telegram gives it from ``offset`` on, and forgets what is
    before; with a negative one, the last."""

    def __init__(self, *before: dict, llegan: tuple[list[dict], ...] = ()) -> None:
        self.reloj = Reloj()
        self.telegram = TelegramFalso(self.reloj)
        self.telegram.responde = self.responde
        self.hay, self.llegan = list(before), list(llegan)
        self.antes: list[httpx.Response] = []  # answers that come before those
        self.visto: list[str] = []

    def responde(self, asked):
        if asked.metodo == "getMe":
            return bien(asked, {"id": 1, "is_bot": True, "username": "kbot_de_prueba_bot"})
        if asked.metodo == "sendMessage":
            return bien(asked)
        assert asked.metodo == "getUpdates"
        if self.antes and asked.campos.get("timeout"):
            return self.antes.pop(0)
        start = asked.campos["offset"]
        if start < 0:
            self.hay = self.hay[start:]
        else:
            self.hay = [u for u in self.hay if u["update_id"] >= start]
        if not self.hay and asked.campos["timeout"]:
            self.reloj.pasa(asked.campos["timeout"])
            self.hay = self.llegan.pop(0) if self.llegan else []
        return httpx.Response(200, json={"ok": True, "result": self.hay[:100]})

    def empareja(self, number: str = NUMERO) -> int:
        return empareja.empareja(self.telegram.cliente(), self.visto.append, number)


def test_the_chat_is_the_one_where_the_number_arrives():
    box = Bandeja(llegan=([mensaje(7, "/start")], [], [mensaje(8, "hola")], [mensaje(9, NUMERO)]))
    assert box.empareja() == CHAT
    assert box.visto[0].startswith("Abre Telegram, busca @kbot_de_prueba_bot")
    assert NUMERO in box.visto[0] and len(box.visto) == 2
    assert box.hay == []  # read: who reads after this does not find the number


@pytest.mark.parametrize("text", ["042 713", " 042713\n", "0 4 2 7 1 3"])
def test_the_spaces_do_not_matter(text):
    assert Bandeja(llegan=([mensaje(1, text)],)).empareja() == CHAT


@settings(deadline=None, report_multiple_bugs=False)
@given(before=st.lists(st.sampled_from([NUMERO, "1", "999999", "hola", "/start"]), max_size=130))
def test_nothing_that_was_there_before_counts(before):
    """Neither as the number nor as an attempt (§13.3.6)."""
    old = [mensaje(n, text, chat=5) for n, text in enumerate(before, start=10)]
    box = Bandeja(*old, llegan=([mensaje(500, NUMERO)],))
    assert box.empareja() == CHAT
    assert len(box.visto) == 2


@pytest.mark.parametrize(
    "other",
    [
        mensaje(1, NUMERO, kind="group", chat=77), mensaje(1, NUMERO, bot=True),
        mensaje(1, NUMERO, kind="channel", chat=77), mensaje(1, NUMERO, chat=-77),
        mensaje(1, None), mensaje(1, 42713), {"update_id": 1, "edited_message": {}},
        {"update_id": 1, "message": None}, {"update_id": 1, "message": {"text": NUMERO}},
    ],
)  # fmt: skip
def test_only_a_private_chat_with_a_person_counts(other):
    """A group where somebody put the bot would read all the notices."""
    box = Bandeja(llegan=([other], [mensaje(2, NUMERO)]))
    assert box.empareja() == CHAT
    assert len(box.visto) == 2
    assert len([p for p in box.telegram.peticiones if p.metodo == "getUpdates"]) >= 4


def test_at_the_fifth_number_that_is_not_it_stops():
    tries = [mensaje(n, f"{n:06}", chat=n) for n in range(1, INTENTOS + 1)]
    box = Bandeja(llegan=(tries[:2], tries[2:], [mensaje(99, NUMERO)]))
    with pytest.raises(SinPareja, match="Demasiados números"):
        box.empareja()
    assert [line for line in box.visto if "no es" in line] == [
        f"Ha llegado un número que no es ({n} de 5)." for n in range(1, 6)
    ]
    box = Bandeja(llegan=([*tries[:4], mensaje(98, NUMERO), tries[4]],))
    assert box.empareja() == CHAT


class Puntual(Bandeja):
    """The number is there from an exact second on, counting from when it was shown, and a question
    that is open ends at exact seconds too, with ``cortes``. What is in between is slow: an answer
    may come later than Telegram was asked for."""

    LENTO = 10

    def __init__(self, llega: float, cortes: dict[float, httpx.Response]) -> None:
        super().__init__()
        self.telegram.tarda = 0.0
        self.cuando = [(llega, mensaje(7, NUMERO)), *cortes.items()]
        self.empieza = 0.0
        self.leido: float | None = None  # when the number was given

    @property
    def acaba(self) -> float:
        return self.empieza + LIMITE

    def empareja(self, number: str = NUMERO) -> int:
        def ensena(line: str) -> None:
            self.empieza = self.empieza or self.reloj.segundos

        return empareja.empareja(self.telegram.cliente(), ensena, number)

    def responde(self, asked):
        if asked.metodo != "getUpdates" or asked.campos["offset"] < 0 or "limit" in asked.campos:
            return super().responde(asked)
        now = self.reloj.segundos
        for second, what in sorted(self.cuando, key=lambda one: one[0]):
            at = self.empieza + second
            waits = isinstance(what, dict)  # the number, until somebody reads it
            if (waits or at >= now) and at <= now + asked.campos["timeout"] + self.LENTO:
                self.reloj.segundos = max(at, now)
                if not waits:
                    return what
                self.leido = self.reloj.segundos
                return httpx.Response(200, json={"ok": True, "result": [what]})
        self.reloj.pasa(asked.campos["timeout"])
        return httpx.Response(200, json={"ok": True, "result": []})

    def a_tiempo(self) -> bool:
        return self.leido is not None and self.leido < self.acaba


@pytest.mark.parametrize(
    ("arrives", "cuts", "counts"),
    [
        (0.5, {}, True), (599.9, {}, True), (600.0, {}, False), (600.1, {}, False),
        # The wait for the turn: an answer ends and there are 1,1 s until the next question.
        (598.0, {597.5: mal(502)}, True), (599.6, {599.5: mal(502)}, False),
        # What Telegram asks to wait.
        (590.0, {589.0: espera(10)}, True), (590.0, {589.0: espera(11)}, False),
        (590.0, {589.0: espera(3000)}, False),
    ],
)  # fmt: skip
def test_the_number_counts_if_it_is_read_before_the_second_600(arrives, cuts, counts):
    """F7E1-09: the same number, right before the limit, at it and right after."""
    box = Puntual(arrives, cuts)
    if counts:
        assert box.empareja() == CHAT
    else:
        with pytest.raises(SinPareja, match="No ha llegado el número en 10 minutos"):
            box.empareja()
        assert box.acaba <= box.reloj.segundos <= box.acaba + 2 * RITMO
    assert box.a_tiempo() == counts


@settings(deadline=None, report_multiple_bugs=False)
@given(
    arrives=st.floats(0, 700),
    cuts=st.dictionaries(
        st.floats(0, 620), st.sampled_from([mal(502), espera(0), espera(25), espera(400)]),
        max_size=6,
    ),
)  # fmt: skip
def test_nothing_is_asked_nor_waited_for_after_the_ten_minutes(arrives, cuts):
    box = Puntual(arrives, cuts)
    try:
        assert box.empareja() == CHAT
        assert box.a_tiempo()
    except SinPareja:
        assert not box.a_tiempo() and box.reloj.segundos >= box.acaba
    for asked in box.telegram.peticiones:
        if "allowed_updates" in asked.campos:
            assert asked.at < box.acaba and asked.at + asked.plazo <= box.acaba + 1e-6


def test_it_waits_ten_minutes_and_no_more():
    box = Bandeja()
    with pytest.raises(SinPareja, match="No ha llegado el número en 10 minutos"):
        box.empareja()
    assert LIMITE <= box.reloj.segundos - Reloj().segundos < LIMITE + 3


def test_what_fails_in_between_does_not_stop_it():
    box = Bandeja(llegan=([mensaje(1, NUMERO)],))
    box.antes = [mal(502), httpx.Response(200, text="<html>"), espera(30), mal(500)]
    assert box.empareja() == CHAT
    waits = [b.at - a.at for a, b in pairwise(box.telegram.peticiones)]
    assert min(waits) >= RITMO and max(waits) >= 30


@pytest.mark.parametrize(
    ("code", "why"),
    [
        (401, "no reconoce la clave"), (404, "no reconoce la clave"), (409, "Otro programa"),
        (500, "no contesta bien"), (403, "no contesta bien"),
    ],
)  # fmt: skip
@pytest.mark.parametrize("method", ["getMe", "getUpdates"])
def test_why_there_is_no_chat_is_said_in_words_and_without_the_key(method, code, why):
    box = Bandeja()
    good = box.responde
    box.telegram.responde = lambda asked: mal(code) if asked.metodo == method else good(asked)
    with pytest.raises(SinPareja, match=why) as failed:
        box.empareja()
    assert CLAVE not in f"{failed.value!r}{box.visto}" and CLAVE.split(":")[1] not in repr(failed)


@pytest.mark.parametrize("name", [None, 3, "", "a b", "x" * 50, "nombre\nfalso"])
def test_a_bot_without_a_name_is_not_one(name):
    box = Bandeja()
    box.telegram.responde = lambda asked: bien(asked, {"username": name, "id": 1})
    with pytest.raises(SinPareja, match="cómo se llama"):
        box.empareja()


def test_the_number_is_of_six_figures_and_another_each_time():
    many = {empareja.numero() for _ in range(300)}
    assert all(re.fullmatch(r"[0-9]{6}", one) for one in many) and len(many) > 290


def test_the_first_message_says_what_will_never_come():
    box = Bandeja()
    empareja.saluda(box.telegram.cliente(), CHAT)
    (sent,) = box.telegram.mensajes
    assert sent.campos["chat_id"] == CHAT
    assert "Nunca te mandará un enlace" in sent.texto and sin_enlaces(sent.texto) == sent.texto
    assert sent.texto[0] not in MARCAS.values()
    box.telegram.responde = lambda asked: mal(403)
    with pytest.raises(SinPareja):
        empareja.saluda(box.telegram.cliente(), CHAT)
