"""AV1, AV2 and AV5 (``02`` §13.3.8): the two programs at once over the same mailbox, with cuts at
any step of the disk and a Telegram that fails as it likes. What was to be told is told, and what is
given as told is what Telegram took."""

from __future__ import annotations

import os
import random
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.avisos import envio
from kbot.avisos.envio import largo
from kbot.avisos.telegram import RITMO

from .apoyo import SIEMPRE, Corte, Mundo, Pasos, bien, caida, espera, mal, servidor

# Long names that are in no table: a notice has what is not known as it is, and several of these
# take more than a message.
PIEZAS = [
    replace(SIEMPRE, nombre=f"svc-pieza{k:02}-{'larga-' * 12}kraken.service", vuelta=f"{k:032x}")
    for k in range(40)
]
MALO = "pieza07"  # Telegram does not take a text that has it
CLASES = ["va"] * 12 + ["se pierde", "no llega", "500", "espera", "espera mucho"]


VECES = 25 if os.name == "nt" else 200  # opening a file takes ten times longer there


class Azar:
    """What goes wrong. All of it comes from one number, which Hypothesis draws: the answers are
    asked from another thread, where it cannot draw any."""

    def __init__(self, world: Mundo, suerte: int, cortes: bool, perdidas: bool) -> None:
        self.world, self.cortes, self.perdidas = world, cortes, perdidas
        self.saca = random.Random(suerte)
        self.esperas: list[tuple[float, int]] = []  # when it was told to wait, and how long
        self.va_bien = False
        world.telegram.responde = self.responde

    def responde(self, asked):
        kind = "va" if self.va_bien else self.saca.choice(CLASES)
        if kind == "se pierde" and self.perdidas:
            return httpx.ReadTimeout("llegó, y no se sabe")
        if kind == "no llega":
            asked.recibida = False
            return httpx.ConnectError("no llegó")
        if kind == "500":
            return mal(500)
        if kind.startswith("espera"):
            seconds = 7 if kind == "espera" else 400
            self.esperas.append((self.world.reloj.segundos + self.world.telegram.tarda, seconds))
            return espera(seconds)
        return mal(400) if MALO in asked.texto else bien(asked)

    def pasada(self, what: str) -> None:
        """One pass of one of them: whole, cut at a step, or with the other one in the middle."""
        other = "envia" if what == "recoge" else "recoge"
        how = "whole"
        if not self.va_bien:
            how = self.saca.choice(["whole", "whole", "cut", "cut done", "both"])
        at = self.saca.randrange(15)

        def step(n, kind, path):
            if n != at:
                return
            if how == "both":
                self.una(other, Pasos())
            elif self.cortes:
                raise Corte

        ops = Pasos() if how == "whole" else Pasos(**{
            "despues" if how == "cut done" else "antes": step
        })  # fmt: skip
        try:
            self.una(what, ops)
        except Corte:  # the machine went off: what is in /run is not there any more
            (self.world.raiz / "run" / "envio.json").unlink(missing_ok=True)
            self.esperas.clear()

    def una(self, what: str, ops: Pasos) -> None:
        if what == "recoge":
            self.world.recoge(ops)
            return
        asked, begins = len(self.world.telegram.peticiones), self.world.reloj.segundos
        try:
            self.world.envia(ops)
        finally:
            self.revisa(asked, begins)

    def revisa(self, asked: int, begins: float) -> None:
        """AV5: what was asked in this pass, and when."""
        new = self.world.telegram.peticiones[asked:]
        assert len(new) <= envio.POR_PASADA
        assert all(p.at - begins < envio.HASTA_S for p in new)
        tarda = self.world.telegram.tarda
        for a, b in pairwise(new):
            assert b.at - a.at >= RITMO + tarda - 1e-6
        for told, seconds in self.esperas:
            late = [p.at for p in new if told < p.at < told + seconds]
            assert not late, f"pidió a los {late[0] - told:.1f} s de {seconds}"


def cambia(world: Mundo, saca: random.Random, units: dict[str, object]) -> None:
    """Some fail, some are well again; now and then, all of them at once."""
    how = saca.choice(["nada", "una", "una", "muchas", "todas bien", "reinicio"])
    at = world.reloj.ahora
    if how == "una":
        unit = saca.choice(PIEZAS)
        bad = units[unit.nombre].activo == "failed"
        units[unit.nombre] = unit if bad else caida(unit, at)
    elif how == "muchas":
        for unit in PIEZAS[: saca.randint(12, 40)]:
            units[unit.nombre] = caida(unit, at)
    elif how == "todas bien":
        units.update({unit.nombre: unit for unit in PIEZAS})
    elif how == "reinicio":
        unit = saca.choice(PIEZAS[:3])
        now = units[unit.nombre]
        units[unit.nombre] = replace(now, reinicios=now.reinicios + 1, desde=at)
    world.systemd = servidor(*units.values())


def historia(world: Mundo, suerte: int, cortes: bool, perdidas: bool) -> None:
    chance = Azar(world, suerte, cortes, perdidas)
    units = {unit.nombre: unit for unit in PIEZAS}
    for _ in range(chance.saca.randint(3, 10)):
        cambia(world, chance.saca, units)
        for what in chance.saca.choice([["recoge", "envia"], ["recoge"], ["envia"]]):
            chance.pasada(what)
            world.reloj.pasa(60)
    # Telegram answers again, and nothing else happens.
    chance.va_bien = True
    for minutes in [1] * 2 + [31] * 2 + [1] * 12:
        chance.pasada("recoge")
        world.reloj.pasa(20)
        chance.pasada("envia")
        world.reloj.pasa(60 * minutes)


def comprueba(world: Mundo) -> list[int]:
    """AV1. How many times each one that was sent arrived."""
    assert world.buzon.nombres("pendientes") == []
    sent, refused = world.en("enviados"), world.en("rechazados")
    assert not sent.keys() & refused.keys()
    assert sent.keys() | refused.keys() == world.deben.keys()
    arrived = world.telegram.avisos()
    times = []
    for name, text in world.deben.items():
        if name in sent:
            assert sent[name] == text and text in arrived, "dado por contado y no llegó entero"
            times.append(arrived.count(text))
        else:
            assert MALO in text
            number = name.removesuffix(".json")
            assert any(number in one for one in arrived), "apartado, y no se ha dicho"
    assert all(largo(p.texto) <= envio.MENSAJE for p in world.telegram.peticiones)
    return times


@settings(max_examples=VECES, deadline=None, report_multiple_bugs=False)
@given(suerte=st.integers(0, 2**32))
def test_what_had_to_be_told_is_told_whatever_goes_wrong(suerte, tmp_path_factory):
    world = Mundo(tmp_path_factory.mktemp("mundo"))
    historia(world, suerte, cortes=True, perdidas=True)
    assert all(n >= 1 for n in comprueba(world))


@settings(max_examples=VECES, deadline=None, report_multiple_bugs=False)
@given(suerte=st.integers(0, 2**32))
def test_without_cuts_or_lost_answers_nothing_arrives_twice(suerte, tmp_path_factory):
    """AV2. Also with the two at once, and with refusals and waits."""
    world = Mundo(tmp_path_factory.mktemp("mundo"))
    historia(world, suerte, cortes=False, perdidas=False)
    assert all(n == 1 for n in comprueba(world))


@pytest.mark.parametrize("hecho", [False, True])
@pytest.mark.parametrize("who", ["recoge", "envia"])
def test_many_critical_ones_and_a_cut_at_every_step(tmp_path, who, hecho):
    """The same, one step after another and without chance: forty services fall at once, which take
    several messages, and the machine goes off at each step of each program."""
    step, cuts = 0, 0
    while True:
        world = Mundo(tmp_path / f"{step}")
        world.systemd = servidor(*(caida(unit, world.reloj.ahora) for unit in PIEZAS[20:]))
        world.recoge()
        world.reloj.pasa(60)
        off = Pasos()

        def cut(n, kind, path, step=step):
            if n == step:
                raise Corte

        setattr(off, "despues" if hecho else "antes", cut)
        try:
            world.recoge(off if who == "recoge" else None)
            world.envia(off if who == "envia" else None)
        except Corte:
            cuts += 1
        else:
            break
        for _ in range(3):
            world.reloj.pasa(60)
            world.recoge()
            world.envia()
        comprueba(world)
        assert len(world.deben) == 20
        step += 1
    assert cuts == off.hechos > 20
    sizes = [largo(asked.texto) for asked in world.telegram.mensajes]
    assert len(sizes) > 1 and sizes[0] > 3000


def test_what_was_saved_is_told_even_if_the_collector_never_comes_back(tmp_path):
    """The sender tells it by itself (§13.3.5), and what is in the mailbox goes out."""
    world = Mundo(tmp_path)
    world.systemd = servidor(caida(SIEMPRE))
    world.recoge()
    world.reloj.pasa(60)
    world.recoge()
    last, told = world.reloj.ahora, []
    world.systemd = RuntimeError("la recogida no arranca")
    for _ in range(30):
        world.reloj.pasa(60)
        before = len(world.telegram.avisos())
        world.envia()
        told += [(world.reloj.ahora - last, text) for text in world.telegram.avisos()[before:]]
    (_, first), (when, second) = told
    assert first.startswith("🔴 Ha dejado de funcionar: el grabador de precios de Kraken.")
    assert second.startswith("🔴 Nadie mira cómo está el bot desde las 03:01")
    assert timedelta(minutes=10) < when < timedelta(minutes=11, seconds=10)
