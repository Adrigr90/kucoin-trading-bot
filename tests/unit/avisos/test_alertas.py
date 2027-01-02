"""AV12 (``02`` §13.3.8) without a base: each alert is told once, however late its transaction
ends, and whenever it ends within a pass. With PostgreSQL, in ``tests/db/test_avisos_db.py``."""

from __future__ import annotations

import json
import random
from contextlib import closing
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.avisos import fuentes
from kbot.core.clock import to_rfc3339

from .apoyo import T0, BaseFalsa


class Lector:
    """The passes over the base. What a pass remembers goes to a file, and the next one reads it."""

    def __init__(self, base: BaseFalsa, desde=T0):
        self.base, self.ahora = base, desde
        self.guardado = json.dumps({"desde": to_rfc3339(desde)})
        self.contadas: list[str] = []

    def pasada(self, corte: bool = False) -> int:
        """``corte``: the machine goes off before what was seen is saved."""
        memory = json.loads(self.guardado)
        with closing(fuentes.abre(self.base.conecta)) as conn:
            read = fuentes.lee_alertas(conn, memory, self.ahora)
        seen = fuentes.ve_base(read, (), memory)
        if not corte:
            self.guardado = json.dumps(memory)
            self.contadas += [h.clave.removeprefix("alerta:prueba:") for h in seen.hechos]
        return len(read.alertas)

    @property
    def piso(self) -> int:
        return json.loads(self.guardado)["piso"]


@settings(max_examples=600, deadline=None, report_multiple_bugs=False)
@given(
    suerte=st.integers(0, 2**32),
    pagina=st.sampled_from([1, 2, 5, 500]),
    cortes=st.booleans(),
)
def test_each_one_is_told_once_however_late_it_ends(suerte, pagina, cortes):
    """Several write at once; each has the lock, takes numbers, is seen and lets the lock go, and
    anything of it may happen between two queries of a pass."""
    chance, base = random.Random(suerte), BaseFalsa()
    open_, alive, n, expected = {}, True, 0, []

    def others(query=""):
        """What the others do before a query, or between two passes."""
        nonlocal n
        while alive and chance.random() < 0.45:
            what = chance.choice(["begins", "writes", "writes", "writes", "is seen", "ends"])
            if what == "begins" and len(open_) < 4:
                n += 1
                open_[f"4/{n}"] = [False, []]
                base.escriben.add(f"4/{n}")
            elif open_:
                who = chance.choice(sorted(open_))
                seen, wrote = open_[who]
                if what == "writes" and not seen:
                    n += 1
                    kind = chance.choice(["alerta", "alerta", "alerta", "fill_recorded"])
                    block = {"bloqueo": "halt_dd", "cambio": "aparece"}
                    more = {"dicho": block} if chance.random() < 0.15 else {}
                    row = base.escribe(f"{n}", lector.ahora, who, tipo=kind, **more)
                    if kind == "alerta" and not more:
                        wrote.append(row.clave.removeprefix("prueba:"))
                elif what == "is seen" and not seen:
                    open_[who][0] = True
                    if chance.random() < 0.15:  # it goes back: nobody will see them
                        base.filas = [f for f in base.filas if f.quien != who]
                        wrote.clear()
                    base.se_ve(who)
                    expected.extend(wrote)
                elif what == "ends" and seen:
                    base.escriben.discard(who)
                    del open_[who]

    lector = Lector(base)
    base.antes = others
    monkey = pytest.MonkeyPatch()
    monkey.setattr(fuentes, "DE_UNA", pagina)
    try:
        for _ in range(chance.randint(5, 40)):
            others()
            lector.ahora += timedelta(seconds=60)
            lector.pasada(corte=cortes and chance.random() < 0.25)
        alive = False  # nobody writes any more, and who was writing ends
        for who, (seen, wrote) in open_.items():
            if not seen:
                expected.extend(wrote)
            base.acaba(who)
        # The blocks are read too, though they are not told here: each takes its place in a page.
        for _ in range(3 + sum(f.tipo == "alerta" for f in base.filas) // pagina):
            lector.pasada()
    finally:
        monkey.undo()
    assert sorted(lector.contadas) == sorted(expected)
    # And nothing is left behind: the floor is where the numbers are.
    assert lector.piso == max((f.seq for f in base.filas), default=0)
    assert json.loads(lector.guardado)["vistas"] == [] and base.abiertas == 0


def test_one_that_writes_for_an_hour_is_waited_for_and_the_rest_are_told_meanwhile():
    """The archiver (§9)."""
    base = BaseFalsa()
    lector = Lector(base)
    base.escribe("archivador", T0, "3/7")
    for n in range(60):
        base.escribe(f"otra {n}", T0)
        lector.pasada()
        assert lector.contadas[-1] == f"otra {n}"
        assert lector.piso == 0
    base.acaba("3/7")
    lector.pasada()
    assert lector.contadas[-1] == "archivador" and len(lector.contadas) == 61
    # Those that wrote after the interval was opened are for the next one.
    lector.pasada()
    lector.pasada()
    assert lector.piso == 61


def test_the_floor_does_not_go_up_if_it_ends_after_who_was_writing_was_asked():
    """F7E1-06: between the third query and the fourth. It was still there: one pass more."""
    base = BaseFalsa()
    lector = Lector(base)
    base.escribe("tarde", T0, "3/7")
    base.escribe("pronto", T0)
    lector.pasada()
    base.antes = lambda query: base.acaba("3/7") if query == fuentes.ALERTAS else None
    lector.pasada()
    assert sorted(lector.contadas) == ["pronto", "tarde"] and lector.piso == 0
    lector.pasada()
    assert lector.piso == 2 and len(lector.contadas) == 2


def test_who_begins_while_the_pass_asks_is_not_left_below():
    """Why the last number is asked before who is writing: whoever has one below it is still among
    those who write."""
    base = BaseFalsa()
    base.escribe("una", T0)
    lector, asked = Lector(base), []

    def meanwhile(query):
        if query in (fuentes.HASTA, fuentes.ESCRIBEN):
            asked.append(query)
            if len(asked) == 2:
                base.escribe("tarde", T0, "3/7")
                base.escribe("pronto", T0)

    base.antes = meanwhile
    lector.pasada()
    lector.pasada()
    assert lector.contadas == ["una", "pronto"]
    base.acaba("3/7")
    lector.pasada()
    assert lector.contadas == ["una", "pronto", "tarde"]


def test_with_a_page_that_is_full_the_floor_waits(monkeypatch):
    monkeypatch.setattr(fuentes, "DE_UNA", 500)
    base = BaseFalsa()
    for n in range(1_203):
        base.escribe(f"{n}", T0)
    lector = Lector(base)
    assert [lector.pasada() for _ in range(3)] == [500, 500, 203]
    assert lector.piso == 1_203
    assert lector.contadas == [f"{n}" for n in range(1_203)]


def test_trades_take_no_place_in_the_page_and_do_not_hold_the_floor(monkeypatch):
    monkeypatch.setattr(fuentes, "DE_UNA", 3)
    base = BaseFalsa()
    for n in range(50):
        base.escribe(f"{n}", T0, tipo="fill_recorded")
    base.escribe("una", T0)
    lector = Lector(base)
    lector.pasada()
    assert lector.contadas == ["una"] and lector.piso == 51


# -- where it begins -------------------------------------------------------------------------------


def test_the_first_time_it_begins_from_then_on_even_if_it_cannot_read_until_later():
    """What was there before is not told; what comes while the base does not answer, it is."""
    base = BaseFalsa()
    for n in range(5):
        base.escribe(f"antes {n}", T0 - timedelta(hours=n + 1))
    lector = Lector(base, T0)
    base.escribe("mientras no contestaba", T0 + timedelta(minutes=3))
    lector.ahora += timedelta(minutes=10)
    lector.pasada()
    assert lector.contadas == ["mientras no contestaba"]


def test_two_written_at_once_with_their_instants_the_other_way_round():
    """The lower number has the later instant: it is not left below. And with more than a page of
    them, no page is another thing than the first."""
    base = BaseFalsa()
    base.escribe("de hace once minutos", T0 - timedelta(minutes=11))
    names = [f"{n}" for n in range(2 * fuentes.DE_UNA)]
    for n, name in enumerate(names):
        base.escribe(name, T0 + timedelta(microseconds=5 if n % 2 else -5))
    lector = Lector(base)
    for _ in range(3):
        lector.pasada()
    assert lector.contadas == names


def test_one_that_was_being_written_at_the_first_reading_is_not_left_below():
    """It took its number, and another one took number and instant before it took its own: with the
    later instant, it has the lower number. The first floor goes before all of them."""
    base = BaseFalsa()
    base.escribe("de antes", T0 - timedelta(hours=1))
    lector = Lector(base)
    base.escribe("sin acabar", T0 + timedelta(seconds=1), "3/7")
    base.escribe("acabada", T0 - timedelta(seconds=1))
    lector.ahora += timedelta(minutes=9)
    lector.pasada()
    assert lector.contadas == ["acabada"]
    base.acaba("3/7")
    lector.pasada()
    assert lector.contadas == ["acabada", "sin acabar"]


def test_another_base_is_read_from_a_day_back():
    """A restored one is behind the one that was lost: its new alerts take numbers below where
    the other was."""
    base = BaseFalsa()
    for n in range(7):
        base.escribe(f"{n}", T0)
    lector = Lector(base)
    lector.pasada()
    assert len(lector.contadas) == 7 and lector.piso == 7
    other = BaseFalsa(base="7312345:99999")  # the same cluster, another database
    other.escribe("de anteayer", T0 - timedelta(days=2))
    other.escribe("0", T0)
    other.escribe("de la otra", T0 + timedelta(minutes=5))
    lector.base, lector.ahora = other, T0 + timedelta(minutes=6)
    lector.pasada()
    assert lector.contadas[7:] == ["0", "de la otra"]  # the mailbox knows the one it told
    assert lector.piso == 3


@pytest.mark.parametrize("fails", list(range(7)))
def test_if_the_base_breaks_in_the_middle_nothing_of_it_is_remembered(fails):
    base = BaseFalsa()
    base.escribe("una", T0)
    lector = Lector(base)
    lector.pasada()
    saved = lector.guardado
    base.escribe("otra", T0)

    def breaks(query):
        if len(base.preguntas) == fails:
            raise OSError("se ha cortado")

    base.preguntas.clear()
    base.antes = breaks
    if fails < 5:
        with pytest.raises(OSError):
            lector.pasada()
        assert base.abiertas == 0
        assert lector.guardado == saved and lector.contadas == ["una"]
    base.antes = lambda query: None
    lector.pasada()
    assert lector.contadas == ["una", "otra"]
