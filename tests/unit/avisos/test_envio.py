"""The sending (``02`` §13.3.5): each answer of Telegram, the pace (AV5), and that nothing is given
as told that was not (AV1, AV2)."""

from __future__ import annotations

from datetime import timedelta
from itertools import pairwise

import httpx
import pytest

from kbot.avisos.buzon import Aviso
from kbot.avisos.envio import ENTRE, MENSAJE, largo
from kbot.avisos.telegram import RITMO
from kbot.core.clock import to_rfc3339
from kbot.upload.durable import write_json

from .apoyo import T0, Corte, Mundo, Pasos, bien, corta_en, espera, mal, primeras


@pytest.fixture
def mundo(tmp_path) -> Mundo:
    world = Mundo(tmp_path)
    late(world)
    return world


def late(world: Mundo) -> None:
    """The one that looks has just ended well."""
    write_json(world.raiz / "buzon" / "latido.json", {"at": to_rfc3339(world.reloj.ahora)})


def pon(world: Mundo, n: int, nivel="aviso", texto="Ha pasado algo, {}", desde=0) -> list[str]:
    """``n`` notices, one a second."""
    notices = [
        Aviso(f"x:{k}", nivel, T0 + timedelta(seconds=k), texto.format(k))
        for k in range(desde, desde + n)
    ]
    world.buzon.deja(notices)
    return [one.texto for one in notices]


def test_what_is_taken_is_moved_and_in_its_order(mundo):
    told = pon(mundo, 4)
    assert mundo.envia()
    assert mundo.telegram.avisos() == told
    assert list(mundo.en("enviados").values()) == told and mundo.en("pendientes") == {}


def test_only_a_critical_one_sounds_and_nothing_brings_a_preview(mundo):
    for k, level in enumerate(("critica", "aviso", "informativa")):
        mundo.buzon.deja([Aviso(f"x:{k}", level, T0 + timedelta(seconds=k), f"de {level}")])
    mundo.envia()
    asked = [p.campos for p in mundo.telegram.peticiones]
    assert [p["disable_notification"] for p in asked] == [False, True, True]
    assert all(p["link_preview_options"] == {"is_disabled": True} for p in asked)
    assert all(p["chat_id"] == 987654321 and "parse_mode" not in p for p in asked)


def test_up_to_ten_go_one_by_one(mundo):
    told = pon(mundo, 10)
    mundo.envia()
    assert [p.texto for p in mundo.telegram.peticiones] == told


def test_ten_requests_at_most_in_a_pass(mundo):
    """Of those that do not fit together in a message. The rest waits for the next one."""
    told = pon(mundo, 12, texto="Ha pasado algo, {}. " + "x" * 3000)
    assert mundo.envia()
    assert len(mundo.telegram.peticiones) == 10 and len(mundo.en("pendientes")) == 2
    mundo.reloj.pasa(60)
    assert mundo.envia()
    assert mundo.telegram.avisos() == told and mundo.en("pendientes") == {}


def test_more_than_ten_go_together_whole_and_none_twice(mundo):
    """F7E1-03: none of them is a number in the message of another."""
    told = pon(mundo, 400, texto="Ha pasado algo, {}. " + "x" * 60)
    passes = 0
    while mundo.en("pendientes"):
        passes += 1
        before = len(mundo.telegram.peticiones)
        assert mundo.envia()
        assert len(mundo.telegram.peticiones) - before <= 10
        mundo.reloj.pasa(60)
    assert mundo.telegram.avisos() == told
    assert passes == 1  # 400 of them fit in ten messages
    assert all(largo(p.texto) <= MENSAJE for p in mundo.telegram.peticiones)


def test_one_critical_among_several_makes_it_sound(mundo):
    pon(mundo, 11)
    pon(mundo, 1, "critica", desde=11)
    mundo.envia()
    (asked,) = mundo.telegram.peticiones
    assert asked.campos["disable_notification"] is False


def test_a_message_takes_what_fits_to_the_last_character(mundo):
    """Counted as Telegram does: a face is two."""
    each = 1000
    gap = largo(ENTRE)
    fits = MENSAJE - 3 * (each + gap)
    sizes = [each, each, each, fits, *[each] * 8]
    for k, size in enumerate(sizes):
        text = "😀" * (size // 2) + "x" * (size % 2)
        mundo.buzon.deja([Aviso(f"x:{k}", "aviso", T0 + timedelta(seconds=k), text)])
    mundo.envia()
    first = mundo.telegram.peticiones[0].texto
    assert largo(first) == MENSAJE and first.count(ENTRE) == 3
    assert len(mundo.telegram.avisos()) == len(sizes)


@pytest.mark.parametrize("seconds", [1, 30, 90, 3600])
def test_too_many_is_waited_for_and_saved(mundo, seconds):
    """429: what was not taken waits, and no pass asks anything before its time."""
    told = pon(mundo, 3)
    answers = [None, espera(seconds)]
    mundo.telegram.responde = lambda asked: (answers.pop(0) if answers else None) or bien(asked)
    assert mundo.envia()
    asked = mundo.telegram.peticiones[-1].at
    for _ in range(seconds // 25 + 4):
        mundo.reloj.pasa(25)
        late(mundo)
        mundo.envia()
    assert mundo.telegram.avisos() == told and not mundo.en("pendientes")
    after = mundo.telegram.peticiones[2].at
    assert seconds <= after - asked - mundo.telegram.tarda < seconds + 30


@pytest.mark.parametrize("seconds", [1, 30, 3600])
def test_the_wait_is_counted_from_the_answer(mundo, seconds):
    """Not from when the pass began: by then it may have lasted half a minute."""
    told = pon(mundo, 9)
    mundo.telegram.tarda = 3.0
    answers = [None, None, None, None, espera(seconds)]
    mundo.telegram.responde = lambda asked: (answers.pop(0) if answers else None) or bien(asked)
    assert mundo.envia() and len(mundo.telegram.peticiones) == 5
    mundo.reloj.pasa(seconds - 0.5)
    late(mundo)
    assert mundo.envia() and len(mundo.telegram.peticiones) == 5
    mundo.reloj.pasa(1)
    assert mundo.envia() and mundo.telegram.avisos() == told


@pytest.mark.parametrize("nothing", [httpx.ReadTimeout("x"), mal(500), mal(502), OSError("x")])
def test_no_answer_ends_the_pass_and_the_next_one_goes_on(mundo, nothing):
    told = pon(mundo, 3)
    answers = [None, nothing]
    mundo.telegram.responde = lambda asked: (answers.pop(0) if answers else None) or bien(asked)
    assert mundo.envia()  # nobody has to do anything
    assert len(mundo.telegram.peticiones) == 2 and len(mundo.en("enviados")) == 1
    mundo.reloj.pasa(60)
    assert mundo.envia()
    assert list(mundo.en("enviados").values()) == told


def test_a_lost_answer_repeats_only_what_was_in_that_message(mundo):
    """It arrived, and nobody knows it: at least once."""
    told = pon(mundo, 3)

    def loses(asked):
        if asked.texto == told[1] and len(mundo.telegram.peticiones) == 2:
            return httpx.ReadTimeout("la respuesta se ha perdido")
        return bien(asked)

    mundo.telegram.responde = loses
    mundo.envia()
    mundo.envia()
    assert mundo.telegram.avisos() == [told[0], told[1], told[1], told[2]]


@pytest.mark.parametrize("code", [401, 403, 404, 302, 418])
def test_what_it_does_not_admit_moves_nothing_and_somebody_has_to_look(mundo, code):
    told = pon(mundo, 2)
    mundo.telegram.responde = lambda asked: mal(code)
    assert not mundo.envia()
    assert len(mundo.telegram.peticiones) == 1
    assert list(mundo.en("pendientes").values()) == told


def refuses(*marks):
    """Telegram says that a message with one of these is not valid."""
    return lambda asked: mal(400) if any(m in asked.texto for m in marks) else bien(asked)


def test_one_that_is_not_valid_is_named_and_kept_apart(mundo):
    told = pon(mundo, 3)
    mundo.telegram.responde = refuses(told[1])
    assert mundo.envia()
    assert list(mundo.en("enviados").values()) == [told[0], told[2]]
    ((name, kept),) = mundo.en("rechazados").items()
    assert kept == told[1]
    assert name.removesuffix(".json") in mundo.telegram.avisos()[1]


def test_when_several_are_not_valid_together_they_go_one_by_one(mundo):
    told = pon(mundo, 12)
    mundo.telegram.responde = refuses(told[7])
    while mundo.en("pendientes"):
        assert mundo.envia()
        mundo.reloj.pasa(60)
    assert list(mundo.en("enviados").values()) == [*told[:7], *told[8:]]
    assert list(mundo.en("rechazados").values()) == [told[7]]


def test_if_not_even_a_fixed_text_is_valid_it_is_not_the_text(mundo):
    """The chat is wrong: nothing is kept apart, and somebody has to look."""
    told = pon(mundo, 12)
    mundo.telegram.responde = lambda asked: mal(400)
    assert not mundo.envia()
    assert list(mundo.en("pendientes").values()) == told
    assert len(mundo.telegram.peticiones) == 3  # all, the first one, and that it cannot be sent


def test_too_many_for_the_text_that_takes_its_place_is_waited_for_too(mundo):
    """F7E1-05: every request is treated alike."""
    told = pon(mundo, 2)
    answers = [mal(400), espera(600)]
    mundo.telegram.responde = lambda asked: answers.pop(0) if answers else bien(asked)
    assert mundo.envia()
    asked = mundo.telegram.peticiones[-1].at
    assert len(mundo.telegram.peticiones) == 2
    for _ in range(12):
        mundo.reloj.pasa(60)
        late(mundo)
        mundo.envia()
    assert mundo.telegram.peticiones[2].at - asked >= 600
    assert list(mundo.en("enviados").values()) == told


@pytest.mark.parametrize("content", [b"", b"{}", b"\xff", b"x" * 70_000])
def test_one_that_cannot_be_read_is_told_and_kept_apart(mundo, content):
    told = pon(mundo, 12)
    name = mundo.buzon.nombres("pendientes")[5]
    (mundo.raiz / "buzon" / "pendientes" / name).write_bytes(content)
    while mundo.buzon.nombres("pendientes"):
        assert mundo.envia()
        mundo.reloj.pasa(60)
    assert list(mundo.en("enviados").values()) == [*told[:5], *told[6:]]
    assert mundo.buzon.nombres("rechazados") == [name]
    assert sum(name.removesuffix(".json") in text for text in mundo.telegram.avisos()) == 1


def test_one_that_is_longer_than_a_message_is_not_lost(mundo):
    """Who looks cuts them long before; but it is not this program that says so."""
    pon(mundo, 1, texto="x" * (MENSAJE + 1))
    assert mundo.envia()
    assert mundo.buzon.nombres("rechazados") and largo(mundo.telegram.avisos()[0]) < 300


@pytest.mark.parametrize("lasts", [0.1, 3.0, 9.9])
def test_no_request_begins_after_thirty_five_seconds(mundo, lasts):
    """Of whatever kind: the unit has 50 s, and a request lasts ten at most."""
    pon(mundo, 9)
    mundo.telegram.tarda = lasts
    mundo.telegram.responde = lambda asked: mal(400) if "algo" in asked.texto else bien(asked)
    begins = mundo.reloj.segundos
    assert mundo.envia()
    starts = [p.at - begins for p in mundo.telegram.peticiones]
    assert max(starts) < 35 and len(starts) <= 10
    assert mundo.reloj.segundos - begins <= 35 + lasts + RITMO
    assert all(b - a >= RITMO for a, b in pairwise(starts))


def test_the_time_is_looked_at_after_the_wait_for_the_turn(mundo):
    """The fourth one ends at 34.5 s. The fifth could only begin at 35.6: it does not."""
    told = pon(mundo, 9)
    mundo.telegram.tarda = 7.8
    assert mundo.envia()
    assert mundo.telegram.avisos() == told[:4] and len(mundo.en("pendientes")) == 5


# -- the one that looks ----------------------------------------------------------------------------


def test_that_nobody_looks_is_told_and_again_every_six_hours_until_it_is_over(mundo):
    told = []
    for _ in range(15 * 60):
        mundo.reloj.pasa(60)
        before = len(mundo.telegram.peticiones)
        assert mundo.envia()
        if len(mundo.telegram.peticiones) > before:
            told.append(round((mundo.reloj.ahora - T0).total_seconds() / 60))
    assert told == [11, 371, 731]
    late(mundo)
    mundo.envia()
    mundo.envia()
    texts = primeras(mundo.telegram.avisos())
    assert len(texts) == 4
    assert all("Nadie mira cómo está el bot desde las 03:00" in text for text in texts[:3])
    assert texts[3] == "🟢 Ya se vuelve a mirar cómo está el bot."
    sounds = [not p.campos["disable_notification"] for p in mundo.telegram.peticiones]
    assert sounds == [True, True, True, False]


def test_that_it_looks_again_is_only_told_if_that_it_did_not_was(mundo):
    mundo.telegram.responde = lambda asked: mal(500)
    mundo.reloj.pasa(1200)
    mundo.envia()
    assert len(mundo.telegram.peticiones) == 1
    mundo.telegram.responde = None
    late(mundo)
    mundo.envia()
    assert len(mundo.telegram.peticiones) == 1


@pytest.mark.parametrize("mark", [None, b"", b"{", b'{"at": 3}', b'{"at": "ayer"}', b"[]", b"3"])
def test_without_its_mark_nobody_looks(mundo, mark):
    path = mundo.raiz / "buzon" / "latido.json"
    path.unlink()
    if mark is not None:
        path.write_bytes(mark)
    mundo.envia()
    (text,) = primeras(mundo.telegram.avisos())
    assert text.startswith("🔴 Nadie mira cómo está el bot.")


@pytest.mark.parametrize("code", [400, 401])
def test_if_that_cannot_be_told_somebody_has_to_look(mundo, code):
    mundo.reloj.pasa(1200)
    mundo.telegram.responde = lambda asked: mal(code)
    assert not mundo.envia()


@pytest.mark.parametrize("what", [b"", b"{", b"[]", b"{}", b'{"espera": 3, "atraso": null}'])
def test_what_it_remembers_if_it_cannot_be_read_costs_a_request(mundo, what):
    told = pon(mundo, 1)
    (mundo.raiz / "run" / "envio.json").write_bytes(what)
    assert mundo.envia()
    assert mundo.telegram.avisos() == told


def test_if_it_cannot_be_remembered_it_goes_on(mundo):
    """/run is full, or is not there: what is sent is sent."""
    told = pon(mundo, 2)
    mundo.telegram.responde = lambda asked: (
        espera(5) if len(mundo.telegram.peticiones) == 1 else bien(asked)
    )
    (mundo.raiz / "run").rmdir()
    assert mundo.envia()
    mundo.reloj.pasa(60)
    assert mundo.envia()
    assert mundo.telegram.avisos() == told


@pytest.mark.parametrize("hecho", [False, True])
@pytest.mark.parametrize("step", range(4))
def test_a_cut_while_moving_repeats_and_loses_none(mundo, step, hecho):
    """Telegram took the message, and the machine went off while its notices were moved."""
    told = pon(mundo, 12)
    with pytest.raises(Corte):
        mundo.envia(corta_en(step, hecho))
    for _ in range(3):
        mundo.reloj.pasa(60)
        late(mundo)
        mundo.envia(Pasos())
    assert list(mundo.en("enviados").values()) == told
    counts = [mundo.telegram.avisos().count(text) for text in told]
    assert set(counts) <= {1, 2}
