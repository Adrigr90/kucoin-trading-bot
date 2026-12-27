"""The comparison of two connections (02 §7.10.5; F5K1-07 and 08), without a network."""

from __future__ import annotations

from typing import Any

import pytest

from kbot.kraken.libro import LibroLocal
from kbot.kraken.traductor import a_ns
from tests.unit.kraken.kraken_falso import CANTIDAD, PRECIO, Kraken
from tests.unit.kraken.plaza import Plaza
from tools import comprueba_libros
from tools.comprueba_libros import Comparador, Fuente

X = "PF_XBTUSD"
S = 10**9


class Dos:
    """Two connections fed by hand with the messages of the same Kraken."""

    def __init__(self) -> None:
        self.kraken = Kraken(100)
        for i in range(30):
            self.kraken.libro.bids[10_000 - i] = 5 + i
            self.kraken.libro.asks[10_001 + i] = 7 + i
        self.comparador = Comparador([X])
        self.fuentes = [Fuente(n, {X: (PRECIO, CANTIDAD)}, self.comparador) for n in (0, 1)]
        self.da(self.kraken.snapshot(0))

    def da(self, message: dict[str, Any], *lados: int) -> None:
        for lado in lados or (0, 1):
            self.fuentes[lado].mensaje(message, None)  # type: ignore[arg-type]

    def nivel_20(self, ns: int, steps: int) -> dict[str, Any]:
        return self.kraken.cambia(ns, True, 9_981, steps)

    def avanza(self, ns: int) -> dict[str, Any]:
        return self.kraken.cambia(ns, False, 10_001, 100 + ns % 97)

    @property
    def medida(self) -> tuple[int, int]:
        m = self.comparador.medidas[X]
        return m.iguales, len(m.distintos)


@pytest.mark.parametrize("tarde", [0, 1])
def test_the_same_time_with_another_prefix_is_no_difference(tarde: int) -> None:
    """The trace of the review: two messages of one time, and one connection has only the first."""
    dos = Dos()
    dos.da(dos.nivel_20(S, 111))
    second = dos.nivel_20(S, 222)
    dos.da(second, 1 - tarde)
    assert dos.medida == (0, 0)
    after = dos.avanza(5 * S)
    dos.da(after, 1 - tarde)  # closed in one of them only
    assert dos.medida == (0, 0)
    dos.da(second, tarde)
    dos.da(after, tarde)
    assert dos.comparador.termina()[X].dice == "igual"
    assert dos.medida == (1, 0)


def test_a_capture_that_ends_between_the_two_has_nothing_to_say() -> None:
    dos = Dos()
    dos.da(dos.nivel_20(S, 111))
    dos.da(dos.nivel_20(S, 222), 0)
    m = dos.comparador.termina()[X]
    assert m.dice == "sin medida" and m.aparte == {"sin cerrar": 2}


def test_a_change_lost_beyond_the_checksum_is_a_difference() -> None:
    dos = Dos()
    dos.da(dos.avanza(S))
    dos.da(dos.nivel_20(2 * S, 111), 0)  # the other one never has it
    dos.da(dos.avanza(3 * S))
    dos.da(dos.avanza(9 * S))
    m = dos.comparador.termina()[X]
    assert m.dice == "distinto" and m.distintos == [a_ns("2026-12-27T10:00:03Z")]
    assert m.iguales == 1 and m.aparte["en una sola conexión"] == 1
    assert not any(f.estados["libro repetido"] for f in dos.fuentes), "the checksum saw nothing"


@pytest.mark.parametrize("lado", [0, 1])
def test_what_a_time_that_goes_back_touches_is_not_compared(lado: int) -> None:
    dos = Dos()
    for t in (1, 2, 3):
        dos.da(dos.avanza(t * S))
    other = 1 - lado
    five, back = dos.nivel_20(5 * S, 111), dos.nivel_20(4 * S, 222)
    dos.da(five, lado)
    dos.da(back, lado)
    dos.da(five, other)
    dos.da(back, other)
    for t in (6, 7):
        dos.da(dos.avanza(t * S))
    m = dos.comparador.termina()[X]
    assert m.iguales == 4 and m.distintos == []  # 1, 2, 3 and 6
    assert m.aparte == {"sin cerrar": 2}


@pytest.mark.parametrize("lado", [0, 1])
@pytest.mark.parametrize("otro_antes", [False, True])
def test_a_time_that_goes_back_takes_away_what_was_compared(lado: int, otro_antes: bool) -> None:
    """F5K1-08: the second message of 2 s comes to one connection after that of 3 s, which had
    closed the group at the exact margin. Nothing of 2 to 3 s may refute SK1, nor count as equal."""
    dos = Dos()
    dos.da(dos.avanza(S))
    dos.da(dos.nivel_20(2 * S, 111))
    second = dos.nivel_20(2 * S, 222)
    if otro_antes:
        dos.da(second, 1 - lado)
    dos.da(dos.avanza(3 * S))
    # the book of 2 s has been compared: different in one case, and equal in the other
    assert dos.medida == ((1, 1) if otro_antes else (2, 0))
    dos.da(second, lado)
    if not otro_antes:
        dos.da(second, 1 - lado)
    assert dos.medida == (1, 0)
    for t in (4, 5, 6):
        dos.da(dos.avanza(t * S))
    m = dos.comparador.termina()[X]
    assert m.dice == "igual" and [*m.en_iguales] == [a_ns(f"2026-12-27T10:00:0{n}Z") for n in "145"]
    # that of 2 s, and that of 3 s if the other connection closed it
    assert m.aparte["la hora retrocede"] == 1 + otro_antes and m.distintos == []


@pytest.mark.parametrize(("ns", "compared"), [(2 * S - 1, 0), (2 * S, 1)])
def test_the_end_of_the_capture_makes_nothing_comparable(ns: int, compared: int) -> None:
    """F5K1-08: a group less than a second old is set apart; at the exact margin it counts."""
    dos = Dos()
    dos.da(dos.nivel_20(S, 111))
    dos.da(dos.nivel_20(S, 222), 0)
    dos.da(dos.avanza(ns))
    m = dos.comparador.termina()[X]
    assert (m.iguales, len(m.distintos)) == (0, compared)
    assert m.aparte["sin el margen al acabar"] == 1 - compared
    assert m.dice == ("distinto" if compared else "sin medida")


def test_a_book_asked_for_again_starts_the_comparison_again() -> None:
    dos = Dos()
    dos.da(dos.avanza(S))
    dos.da(dos.kraken.cambia(2 * S, True, 10_000, 9), 0)  # lost by the other, and seen by its sum
    dos.da(dos.avanza(3 * S))
    dos.da(dos.avanza(4 * S))
    assert dos.fuentes[1].estados["libro repetido"] == 1 and X not in dos.fuentes[1].libros
    dos.da(dos.avanza(5 * S))
    dos.da(dos.kraken.snapshot(6 * S), 1)
    dos.da(dos.avanza(7 * S))
    dos.da(dos.avanza(8 * S))
    m = dos.comparador.termina()[X]
    assert m.dice == "igual" and m.iguales == 2  # 1 and 7: neither the hole nor the snapshot
    assert m.distintos == []


def test_a_disconnection_leaves_its_last_group_open() -> None:
    dos = Dos()
    dos.da(dos.avanza(S))
    dos.fuentes[0].estado("disconnected", None, "")  # type: ignore[arg-type]
    dos.da(dos.avanza(2 * S), 1)
    dos.da(dos.kraken.snapshot(3 * S), 0)
    for t in (4, 5, 6):
        dos.da(dos.avanza(t * S))
    m = dos.comparador.termina()[X]
    assert (m.iguales, m.distintos) == (2, [])  # 4 and 5


def test_nothing_is_kept_of_what_was_compared() -> None:
    dos = Dos()
    for t in range(1, 60):
        dos.da(dos.avanza(t * S))
    assert dos.medida[0] >= 55
    assert all(len(s.cerrados) <= 3 for s in dos.comparador._lados.values())


def test_a_change_needs_its_snapshot() -> None:
    with pytest.raises(ValueError, match="before its snapshot"):
        Comparador([X]).llega(0, X, 1, lambda: LibroLocal(1, 0, 0))


def test_without_contracts_they_are_those_of_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """As Kraken calls them, and the ten of the level 50, not the twenty of the universe."""
    names = [f"PF_M{n:02d}USD" for n in range(25)]
    answers = {
        "instruments": {"instruments": [Plaza(names).contrato(n) for n in names]},
        "tickers": {
            "tickers": [
                {"symbol": name, "volumeQuote": str(1000 - n), "bid": "1", "ask": "2"}
                for n, name in enumerate(names)
            ]
        },
    }
    monkeypatch.setattr(comprueba_libros, "_pide", answers.__getitem__)
    assert comprueba_libros.del_servicio() == names[:10]
    asked: list[list[str]] = []

    async def mide(contratos: list[str], segundos: float) -> Any:
        asked.append(contratos)
        return {}, []

    monkeypatch.setattr(comprueba_libros, "mide", mide)
    assert comprueba_libros.main([]) == 0
    assert comprueba_libros.main([X]) == 0
    assert asked == [names[:10], [X]]
    answers["tickers"] = {"tickers": []}
    assert comprueba_libros.main([]) == 2, "nothing measured is not without differences"
