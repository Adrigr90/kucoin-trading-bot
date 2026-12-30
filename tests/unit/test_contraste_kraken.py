"""The files and the report of the comparison with Kraken's rule (02 §7.12.4 and §7.12.5; KS2 and
KS8): what is kept, when a life is final, and when its window concludes and what it says."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from fractions import Fraction as F
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kbot.capa.alimento import Corte
from kbot.capa.contraste_plaza import Ejecucion, Medida, Situacion, ns
from kbot.core.instancia import INSTANCES, KRAKEN, Instance
from kbot.kraken.cuentas import (
    FALTA_TASA,
    HORA,
    Financiacion,
    Hora,
    Juicio,
    Lectura,
    Liquidaciones,
    Tasa,
)
from kbot.kraken.referencia import DatoError
from tools import contraste_kraken as c

READ_ONLY = "SET default_transaction_read_only = on"
OPENED = datetime(2027, 2, 1, 7, 30, tzinfo=UTC)
DAY = timedelta(days=1)
NOBODY = dict.fromkeys(Lectura)
GOOD = Liquidaciones(Juicio.ACREDITADA, NOBODY)
HOURS = (
    Hora(ns(OPENED), F(1, 2), F(1, 3), F(1, 6), F(1, 30), F(-1, 30)),
    Hora(ns(OPENED) + HORA, F(-1, 7), F(1, 7), F(-2, 7), F(0), F(0)),
)
MEASURED = Medida(
    vida="p1",
    simbolo="PFXBTUSD",
    familia="tendencia",
    abierta=OPENED + timedelta(hours=1),
    cerrada=OPENED + timedelta(hours=3),
    visto=OPENED + timedelta(hours=3),
    res=D("12.5"),
    comisiones=D("0.75"),
    financiacion=Financiacion(HOURS),
    falta="",
    finales=(GOOD,),
    ejecuciones=(
        Ejecucion(OPENED, True, D("99"), D("100"), ((D("100"), 1), (D("101.5"), 2))),
        Ejecucion(OPENED, False, None, None, ((D("98"), 3),)),
        Ejecucion(OPENED, False, D("99"), D("100"), ((D("99"), 3),)),
    ),
)
CLOSED = Situacion("r1", "PFXBTUSD", Corte(7, OPENED), OPENED + timedelta(hours=3), True)
CARD = c.ficha(MEASURED, True)


def says(rule: str, what: str, found: object, want: object) -> None:
    if found != want:
        raise AssertionError(f"{rule} | {what}: {found}, and not {want}")


def answer(*rows: tuple[str, str, str]) -> str:
    said = [{"timestamp": f"2027-02-01T{hour}:00:00Z"} for hour, _, _ in rows]
    text = json.dumps({"result": "success", "rates": said})
    for hour, relative, absolute in rows:  # its numbers as Kraken writes them, and not as floats
        at = f'"timestamp": "2027-02-01T{hour}:00:00Z"'
        text = text.replace(
            at, f'{at}, "relativeFundingRate": {relative}, "fundingRate": {absolute}'
        )
    return text


def test_the_rates_are_read_as_they_came(tmp_path: Path) -> None:
    exact = "0.357597351223112124"
    c.guarda_tasas(tmp_path, "PFXBTUSD", answer(("07", "0.000004", exact)), OPENED)
    later = answer(("07", "0.000004", exact), ("08", "-0.1", "-2"))
    c.guarda_tasas(tmp_path, "PFXBTUSD", later, OPENED + DAY)
    c.guarda_tasas(tmp_path, "PFXBTUSDX", answer(("09", "1", "1")), OPENED)
    first = ns(datetime(2027, 2, 1, 7, tzinfo=UTC))
    want = {
        first: Tasa(first, D("0.000004"), D(exact)),
        first + HORA: Tasa(first + HORA, D("-0.1"), D("-2")),
    }
    says("KS2", "all of its answers", c.lee_tasas(tmp_path, "PFXBTUSD"), want)
    says("KS2", "none yet", c.lee_tasas(tmp_path, "PFETHUSD"), {})


@pytest.mark.parametrize("which", ["touched", "another"])
def test_a_rate_that_changed_is_not_used(tmp_path: Path, which: str) -> None:
    path = c.guarda_tasas(tmp_path, "PFXBTUSD", answer(("07", "0.1", "2")), OPENED)
    if which == "touched":
        path.write_text(answer(("07", "0.1", "3")), encoding="utf-8")
    else:
        c.guarda_tasas(tmp_path, "PFXBTUSD", answer(("07", "0.1", "3")), OPENED + DAY)
    with pytest.raises(c.ContrasteError):
        c.lee_tasas(tmp_path, "PFXBTUSD")


@pytest.mark.parametrize("absolute", ['"x"', "null", "NaN"])
def test_a_rate_that_is_not_a_number_is_refused(tmp_path: Path, absolute: str) -> None:
    c.guarda_tasas(tmp_path, "PFXBTUSD", answer(("07", "0.1", absolute)), OPENED)
    with pytest.raises((DatoError, ValueError)):
        c.lee_tasas(tmp_path, "PFXBTUSD")


def test_a_life_is_the_same_out_of_its_file() -> None:
    says("KS2", "its card", c.de_json(c.a_json(CARD, MEASURED)), CARD)
    says("KS2", "its parts", CARD.partes, (F(-5, 42), F(1, 30), F(-1, 30)))
    says("KS2", "its hours", (CARD.asentado, CARD.exacto), (F(5, 14), F(10, 21)))
    says("KS2", "nothing cancels", CARD.absoluta, F(1, 6) + F(2, 7))
    says("KS4", "the far ones", (len(CARD.lejos), CARD.sin_libro), (1, 1))
    says("KS4", "what it says", "2 a 101.5" in CARD.lejos[0] and "compra" in CARD.lejos[0], True)
    alive = c.ficha(replace(MEASURED, cerrada=None, res=None, financiacion=None, falta="x"), False)
    says("KS8", "an open one", c.de_json(c.a_json(alive)), alive)
    says("KS2", "it is not measured", alive.medida, False)


def test_a_life_is_final_when_nothing_can_change_it() -> None:
    closed = CLOSED.cerrada
    assert closed is not None
    unpublished = replace(MEASURED, financiacion=None, falta=FALTA_TASA)
    blind = replace(MEASURED, finales=(GOOD, Liquidaciones(Juicio.SIN_MEDIR, NOBODY, FALTA_TASA)))
    lost = replace(MEASURED, financiacion=None, falta="su resultado está corregido")
    soon, late = closed + timedelta(hours=47, minutes=59), closed + timedelta(hours=48)
    for what, one, measured, now, want in (
        ("released and measured", CLOSED, MEASURED, closed, True),
        ("open", replace(CLOSED, cerrada=None), MEASURED, late, False),
        ("not released", replace(CLOSED, soltada=False), MEASURED, late, False),
        ("without a rate yet", CLOSED, unpublished, soon, False),
        ("without a rate in an end", CLOSED, blind, soon, False),
        ("without a rate that will not come", CLOSED, unpublished, late, True),
        ("with a reason that does not change", CLOSED, lost, closed, True),
    ):
        says("KS2", what, c.definitiva(one, measured, now), want)


def lives(number: int, day: float = 1, **more: object) -> list[c.Ficha]:
    return [
        replace(CARD, vida=f"{day}-{i}", abierta=OPENED + day * DAY, **more) for i in range(number)
    ]


def test_a_window_concludes_after_its_thirty_days() -> None:
    end = OPENED + 30 * DAY
    cards = [*lives(100), *lives(5, 30)]
    early = c.ventana(cards, OPENED, end - timedelta(microseconds=1))
    says("KS2", "before", (early.concluida, early.cambia), (False, None))
    window = c.ventana(cards, OPENED, end)
    says("KS2", "at its end", (window.concluida, window.fin, len(window.vidas)), (True, end, 100))
    pending = c.ventana([*cards, *lives(1, 29, definitiva=False)], OPENED, end + 9 * DAY)
    says("KS2", "with one not ended", (pending.concluida, pending.fin), (False, end))


def test_a_window_with_too_many_lost_goes_on_until_they_are_few() -> None:
    lost = lives(2, falta="su resultado está corregido")
    cards = [*lost, *lives(100, 2), *lives(98, 31.5), *lives(50, 33)]
    end = OPENED + 30 * DAY
    window = c.ventana(cards, OPENED, end + DAY)
    says("KS2", "2 of 102", (window.concluida, window.cambia), (False, None))
    window = c.ventana(cards, OPENED, end + 9 * DAY)
    says("KS2", "2 of 200", (window.concluida, window.fin, len(window.vidas)),
         (True, end + 2 * DAY, 200))  # fmt: skip


def test_the_model_is_changed_beyond_five_per_cent_of_the_fees() -> None:
    now = OPENED + 31 * DAY
    for absolute, fees, want in (
        (F(5, 100), "1", False),
        (F(5000001, 100000000), "1", True),
        (F(0), "0", None),
        (F(1), "0", None),
    ):
        cards = lives(3, absoluta=absolute, comisiones=D(fees))
        found = c.ventana(cards, OPENED, now).cambia
        says("KS2", f"{absolute} with {fees}", found, want)
    lost = lives(1, absoluta=F(9), comisiones=D(900), falta="x")  # neither what they lack nor pay
    for part, want in ((F(1, 100), False), (F(6, 100), True)):
        many = lives(100, absoluta=part, comisiones=D(1))
        found = c.ventana([*many, *lost], OPENED, now).cambia
        says("KS2", f"the lost ones do not count, with {part}", found, want)


def test_the_report_separates_the_groups() -> None:
    cards = [
        replace(CARD, vida="buena", res=D(10)),
        replace(CARD, vida="mala", res=D(-4)),
        replace(
            CARD, vida="dudosa", juicio=Juicio.DISCUTIBLE, motivos=("mark_margen",), res=D(-90)
        ),
        replace(CARD, vida="ciega", juicio=Juicio.SIN_MEDIR, motivos=("un minuto",), res=D(7)),
        replace(CARD, vida="viva", cerrada=None, definitiva=False, res=None, falta="sigue abierta"),
        replace(CARD, vida="reciente", definitiva=False, res=D(1000)),
    ]
    text = "\n".join(c.informe(cards, OPENED, OPENED + DAY))
    whole = text.split("### Todas las estrategias")[1].split("###")[0]
    for row in (
        "| todas | 4 | 2 | -77.000000 | -19.250000 |",
        "| acreditadas | 2 | 1 | 6.000000 | 3.000000 |",
        "| discutibles | 1 | 0 | -90.000000 | -90.000000 |",
        "| sin medir | 1 | 1 | 7.000000 | 7.000000 |",
    ):
        says("KS8", row, row in whole, True)
    for want in (
        "**Sin concluir:** no han pasado sus 30 días",
        "condicionado a haber pasado esta comprobación",
        "### tendencia",
        "Sin acabar: 2 vidas",
        "| dudosa | PFXBTUSD |",
        "| ciega | PFXBTUSD |",
        "| viva | PFXBTUSD | abierta |",
    ):
        says("KS8", want, want in text, True)
    says("KS8", "the good one is not apart", "| buena |" in text, False)
    says("KS4", "the far ones", "Son 6. Sin su libro para mirarlo: 6." in text, True)


@pytest.mark.parametrize(
    ("absolute", "fees", "said"),
    [
        (F(1), "1", "El modelo se cambia"),
        (F(0), "1", "El modelo se mantiene"),
        (F(0), "0", "No hay nada que concluir"),
    ],
)
def test_the_report_says_what_to_do(absolute: F, fees: str, said: str) -> None:
    cards = lives(3, absoluta=absolute, comisiones=D(fees))
    text = "\n".join(c.informe(cards, OPENED, OPENED + 40 * DAY))
    says("KS2", said, said in text and "Sin concluir" not in text, True)


def test_the_report_is_written_from_the_folder(tmp_path: Path) -> None:
    (tmp_path / "vidas").mkdir()
    (tmp_path / "vidas" / "r1.json").write_text(c.a_json(CARD, MEASURED), encoding="utf-8")
    says("KS2", "without its account", c.main(["informe", str(tmp_path)]), 2)
    said = {"cuenta": 1, "abierta": OPENED.isoformat()}
    (tmp_path / "cuenta.json").write_text(json.dumps(said), encoding="utf-8")
    says("KS2", "it ends well", c.main(["informe", str(tmp_path)]), 0)
    text = (tmp_path / "informe.md").read_text(encoding="utf-8")
    says("KS2", "its life", "| todas | 1 | 1 | 12.500000 |" in text, True)


def test_each_day_it_reads_the_base_of_kraken_and_writes_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rates of another folder are only read; the report is made with a warning."""
    asked: list[tuple[str, str]] = []
    done: list[str] = []

    class Base:
        def execute(self, order: str) -> None:
            done.append(order)

        def commit(self) -> None:
            done.append("commit")

    @contextmanager
    def connect(dsn: str, instance: Instance) -> Iterator[Base]:
        asked.append((dsn, instance.name))
        yield Base()

    def mide(folder: Path, conn: Base, account: int, _model: Any, _now: Any, rates: Path) -> int:
        says("KS2", "what it only reads", done[-2:], [READ_ONLY, "commit"])
        says("KS2", "its folders", (folder, account, rates), (tmp_path / "own", 7, tmp_path / "r"))
        said = json.dumps({"cuenta": 7, "abierta": OPENED.isoformat()})
        folder.mkdir()
        (folder / "cuenta.json").write_text(said, encoding="utf-8")
        return 1

    monkeypatch.delenv("KBOT_CONTRASTE_DSN", raising=False)
    monkeypatch.setattr(c, "connect", connect)
    monkeypatch.setattr(c, "mide", mide)
    monkeypatch.setattr(c, "leer", lambda *_: SimpleNamespace(modelo=None))
    order = ["medir", str(tmp_path / "own"), "--cuenta", "7", "--tasas", str(tmp_path / "r")]
    says("KS8", "the warning is not lost", c.main([*order, "--informe"]), 1)
    says("KS2", "whose base", asked, [(INSTANCES[KRAKEN].dsn("kbot_broker"), KRAKEN)])
    says("KS2", "its report", (tmp_path / "own" / "informe.md").exists(), True)
