"""The files and the report of the comparison with Kraken's rule (02 §7.12.4 and §7.12.5; KS2 and
KS8): what is kept, when a life is final, and when its window concludes and what it says."""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator, Sequence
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
CLOSED = Situacion(
    *("r1", "p1", "PFXBTUSD", "tendencia", OPENED + timedelta(minutes=59)),
    *(Corte(7, OPENED), OPENED + timedelta(hours=3), True),
)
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
        path.write_bytes(gzip.compress(answer(("07", "0.1", "3")).encode()))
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


def census(cards: Sequence[c.Ficha], at: datetime, whole: bool = True) -> c.Censo:
    return c.Censo(1, OPENED, at, whole, tuple(cards))


def lives(number: int, day: float = 1, **more: object) -> list[c.Ficha]:
    return [
        replace(CARD, vida=f"{day}-{i}", abierta=OPENED + day * DAY, **more) for i in range(number)
    ]


def test_a_window_concludes_after_its_thirty_days() -> None:
    end = OPENED + 30 * DAY
    cards = [*lives(100), *lives(5, 30)]
    early = c.ventana(census(cards, end - timedelta(microseconds=1)))
    says("KS2", "before", (early.concluida, early.cambia), (False, None))
    window = c.ventana(census(cards, end))
    says("KS2", "at its end", (window.concluida, window.fin, len(window.vidas)), (True, end, 100))
    pending = c.ventana(census([*cards, *lives(1, 29, definitiva=False)], end + 9 * DAY))
    says("KS2", "with one not ended", (pending.concluida, pending.fin), (False, end))


def test_a_window_with_too_many_lost_goes_on_until_they_are_few() -> None:
    lost = lives(2, falta="su resultado está corregido")
    cards = [*lost, *lives(100, 2), *lives(98, 31.5), *lives(50, 33)]
    end = OPENED + 30 * DAY
    window = c.ventana(census(cards, end + DAY))
    says("KS2", "2 of 102", (window.concluida, window.cambia), (False, None))
    window = c.ventana(census(cards, end + 9 * DAY))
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
        found = c.ventana(census(cards, now)).cambia
        says("KS2", f"{absolute} with {fees}", found, want)
    lost = lives(1, absoluta=F(9), comisiones=D(900), falta="x")  # neither what they lack nor pay
    for part, want in ((F(1, 100), False), (F(6, 100), True)):
        many = lives(100, absoluta=part, comisiones=D(1))
        found = c.ventana(census([*many, *lost], now)).cambia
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
    text = "\n".join(c.informe(census(cards, OPENED + DAY), OPENED + DAY))
    whole = text.split("### Todas las estrategias")[1].split("###")[0]
    for row in (
        "| todas | 4 | 2 | -77.000000 | -19.250000 |",
        "| acreditadas | 2 | 1 | 6.000000 | 3.000000 |",
        "| discutibles | 1 | 0 | -90.000000 | -90.000000 |",
        "| sin medir | 1 | 1 | 7.000000 | 7.000000 |",
    ):
        says("KS8", row, row in whole, True)
    for want in (
        "**Sin concluir:** no habían pasado sus 30 días",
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
    text = "\n".join(c.informe(census(cards, OPENED + 40 * DAY), OPENED + 40 * DAY))
    says("KS2", said, said in text and "Sin concluir" not in text, True)


def test_the_report_is_written_from_the_folder(tmp_path: Path) -> None:
    (tmp_path / "vidas").mkdir()
    (tmp_path / "vidas" / "r1.json").write_text(c.a_json(CARD, MEASURED), encoding="utf-8")
    says("KS2", "without its census", c.main(["informe", str(tmp_path)]), 2)
    c.escribe_censo(tmp_path, census([], OPENED), {"r1": None})
    says("KS2", "it ends well", c.main(["informe", str(tmp_path)]), 0)
    text = (tmp_path / "informe.md").read_text(encoding="utf-8")
    says("KS2", "its life", "| todas | 1 | 1 | 12.500000 |" in text, True)


def test_each_day_it_reads_the_base_of_kraken_and_writes_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rates of another folder are only read; the report is made with a warning, and also when
    the measure breaks."""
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
        says("KS2", "its folders", (folder, account, rates), (tmp_path / "own", 1, tmp_path / "r"))
        c.escribe_censo(folder, census([], OPENED), {})
        return 1

    monkeypatch.delenv("KBOT_CONTRASTE_DSN", raising=False)
    monkeypatch.setattr(c, "connect", connect)
    monkeypatch.setattr(c, "mide", mide)
    monkeypatch.setattr(c, "leer", lambda *_: SimpleNamespace(modelo=None))
    order = ["medir", str(tmp_path / "own"), "--cuenta", "1", "--tasas", str(tmp_path / "r")]
    says("KS8", "the warning is not lost", c.main([*order, "--informe"]), 1)
    says("KS2", "whose base", asked, [(INSTANCES[KRAKEN].dsn("kbot_broker"), KRAKEN)])
    report = tmp_path / "own" / "informe.md"
    says("KS2", "its report", report.exists(), True)

    def breaks(folder: Path, *_: object) -> int:
        c.escribe_censo(folder, census([], OPENED + 31 * DAY, whole=False), {})
        raise RuntimeError("the base went away")

    monkeypatch.setattr(c, "mide", breaks)
    with pytest.raises(RuntimeError):
        c.main([*order, "--informe"])
    said = report.read_text(encoding="utf-8")
    says("KS2", "one that did not end", "la última medida no acabó" in said, True)


@pytest.mark.parametrize("where", ["configuration", "connection", "account"])
@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("report", [True, False])
def test_a_measure_that_does_not_begin_leaves_no_conclusion_of_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, before: bool, report: bool
) -> None:
    """F5K2-15: whatever fails, the census and the report are of an attempt that did not end."""

    class Base:
        def execute(self, order: str, *_: object) -> Any:
            if "paper_accounts" in order:
                raise RuntimeError("the base went away")

        def commit(self) -> None:
            pass

    @contextmanager
    def connect(_dsn: str, _instance: Instance) -> Iterator[Base]:
        if where == "connection":
            raise RuntimeError("no base")
        yield Base()

    def leer(*_: object) -> Any:
        if where == "configuration":
            raise c.ConfiguracionInvalida("not that one")
        return SimpleNamespace(modelo=None)

    monkeypatch.delenv("KBOT_CONTRASTE_DSN", raising=False)
    monkeypatch.setattr(c, "connect", connect)
    monkeypatch.setattr(c, "leer", leer)
    said = tmp_path / "informe.md"
    if before:
        c.escribe_censo(tmp_path, census([], OPENED + 31 * DAY), {})
        c.escribe_informe(tmp_path, OPENED + 31 * DAY)
        says("KS2", "that of before", "Sin concluir" in said.read_text(encoding="utf-8"), False)
    order = ["medir", str(tmp_path), "--cuenta", "1", *(["--informe"] if report else [])]
    if where == "configuration":
        says("KS2", "it fails", c.main(order), 2)
    else:
        with pytest.raises(RuntimeError):
            c.main(order)
    text = said.read_text(encoding="utf-8") if said.exists() else "none"
    says("KS2", "the report", "**Sin concluir:**" in text, True)
    if before:
        says("KS2", "the census", c.lee_censo(tmp_path).completo, False)
        says("KS2", "the report, made again", c.main(["informe", str(tmp_path)]), 0)
        text = said.read_text(encoding="utf-8")
        says("KS2", "what it says", "la última medida no acabó" in text, True)


def test_the_measure_of_another_account_or_over_a_broken_census(tmp_path: Path) -> None:
    """The first touches nothing, for the folder is not its own; the second concludes nothing."""
    c.escribe_censo(tmp_path, census([], OPENED + 31 * DAY), {})
    c.escribe_informe(tmp_path, OPENED + 31 * DAY)
    files = [tmp_path / name for name in ("censo.json", "informe.md")]
    before = [p.read_bytes() for p in files]
    says("KS2", "another account", c.main(["medir", str(tmp_path), "--cuenta", "8"]), 2)
    says("KS2", "what is there", [p.read_bytes() for p in files], before)
    broken = ("", "{", "null", "{}", "[]", '"1"', '{"cuenta": "1"}', '{"cuenta": true}',
              '{"cuenta": 1.0}', '{"cuenta": null}', '{"cuenta": [1]}')  # fmt: skip
    for text in (*broken, b"\xff"):
        files[0].write_bytes(text if isinstance(text, bytes) else text.encode())
        files[1].write_bytes(before[1])
        for more in ([], ["--informe"]):
            says("KS2", f"{text!r}", c.main(["medir", str(tmp_path), "--cuenta", "1", *more]), 2)
            said = files[1].read_text(encoding="utf-8")
            says("KS2", f"the report over {text!r}", "**Sin concluir:**" in said, True)


# The census (F5K2-07): what could not be measured is in the report too.


class Cuenta:
    """The base of an account, whose lives the test says; some of them fail when measured."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.folder, self.lives, self.broken = folder, [CLOSED], set[str]()
        self.stuck = False
        monkeypatch.setattr(c, "vidas", self.vidas)
        monkeypatch.setattr(c, "medir", self.medir)

    def execute(self, *_: object) -> Cuenta:
        return self

    def fetchone(self) -> tuple[datetime]:
        return (OPENED,)

    def rollback(self) -> None:
        pass

    def vidas(self, *_: object) -> list[Situacion]:
        if self.stuck:
            raise RuntimeError("the base went away")
        return self.lives

    def medir(self, _conn: Any, _account: int, one: Situacion, *_: object) -> Medida:
        if one.reserva in self.broken:
            raise RuntimeError("falta\nevidencia | x")
        return replace(MEASURED, vida=one.vida, financiacion=Financiacion(()))

    def life(self, name: str, **more: object) -> Situacion:
        return replace(CLOSED, reserva=name, vida=f"p-{name}", **more)

    def mide(self, now: datetime) -> int:
        conn: Any = self
        return c.mide(self.folder, conn, 1, None, now)

    def says(self, now: datetime) -> tuple[bool, int, int, str]:
        """Whether it concludes, how many lives there are, how many were lost, and the report: read
        by itself, as another process does."""
        try:
            found = c.lee_censo(self.folder)
        except c.ContrasteError as error:
            raise AssertionError(f"KS2 | the folder is not read: {error}") from error
        window = c.ventana(found)
        lost = len(window.vidas) - len(window.medidas)
        return window.concluida, len(window.vidas), lost, "\n".join(c.informe(found, now))


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Cuenta:
    return Cuenta(tmp_path, monkeypatch)


END = OPENED + 30 * DAY


@pytest.mark.parametrize("before", [False, True], ids=["sin archivo", "con archivo"])
def test_a_life_that_fails_is_in_the_report_until_it_is_measured(
    account: Cuenta, before: bool
) -> None:
    """With a file from before, what it said is no longer what there is."""
    good, bad = account.life("buena"), account.life("mala")
    account.lives = [good, bad]
    if before:  # measured when it was not released yet: its file is not final
        account.lives = [good, replace(bad, soltada=False)]
        says("KS2", "the first time", account.mide(OPENED + DAY), 0)
        account.lives = [good, bad]
    account.broken = {"mala"}
    says("KS2", "it warns", account.mide(END), 1)
    concluded, number, lost, text = account.says(END + DAY)
    says("KS2", "with one of two lost", (concluded, number, lost), (False, 2, 1))
    row = "| p-mala | PFXBTUSD |"
    says("KS8", "it is told apart", row in text, True)
    says("KS8", "with its reason", "no se pudo medir: RuntimeError: falta evidencia / x" in text,
         True)  # fmt: skip
    account.broken = set()
    says("KS2", "it is measured", account.mide(END), 0)
    concluded, number, lost, text = account.says(END + DAY)
    says("KS2", "once it is, and once only", (concluded, number, lost), (True, 2, 0))
    says("KS8", "nothing is told apart", row in text, False)
    account.broken = {"mala"}
    says("KS2", "a final one is not measured again", account.mide(END), 0)


@pytest.mark.parametrize(("number", "want"), [(99, False), (100, True), (101, True)])
def test_the_failures_count_in_the_one_per_cent(account: Cuenta, number: int, want: bool) -> None:
    account.lives = [account.life(f"{i:03}") for i in range(number)]
    account.broken = {"000"}
    account.mide(END)
    concluded, found, lost, _ = account.says(END)
    says("KS2", f"1 of {number}", (concluded, found, lost), (want, number, 1))


def test_a_failure_of_a_recent_life_is_waited_for(account: Cuenta) -> None:
    """Up to 48 hours after its close it may be measured yet: it is not one of the lost."""
    late = END - timedelta(hours=1)
    account.lives = [account.life(f"{i:03}") for i in range(200)]
    account.lives += [account.life("mala", consumida=late, cerrada=late)]
    account.broken = {"mala"}
    for after, want in ((47, False), (49, True)):
        account.mide(late + timedelta(hours=after))
        says("KS2", f"after {after} hours", account.says(END)[0], want)


def test_a_life_that_cannot_be_replayed_yet_is_one_of_them(account: Cuenta) -> None:
    """An entry without a batch after it, or without its position: nothing failed, and it waits."""
    account.lives += [account.life("nueva", corte=None, cerrada=None, soltada=False)]
    says("KS2", "nothing to warn of", account.mide(END), 0)
    concluded, number, lost, text = account.says(END)
    says("KS2", "it is waited for", (concluded, number, lost), (False, 2, 1))
    says("KS8", "it is told", "| p-nueva | PFXBTUSD | abierta |" in text, True)


@pytest.mark.parametrize("where", ["al enumerar", "al escribir una vida", "al acabar"])
def test_a_measure_that_does_not_end_concludes_nothing(
    account: Cuenta, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Though the one before did: what there is now, nobody knows."""
    account.mide(END)
    says("KS2", "the one before", account.says(END)[0], True)
    account.lives += [account.life("otra")]
    if where == "al enumerar":
        account.stuck = True
    else:
        write, name = c._escribe, "otra.json" if where == "al escribir una vida" else "censo.json"

        def full(path: Path, text: str) -> None:
            if path.name == name and '"completo": false' not in text:
                raise OSError("no space left")
            write(path, text)

        monkeypatch.setattr(c, "_escribe", full)
    with pytest.raises((RuntimeError, OSError)):
        account.mide(END + DAY)
    concluded, *_, text = account.says(END + DAY)
    says("KS2", "nothing is concluded", concluded, False)
    says("KS2", "it says why", "**Sin concluir:** la última medida no acabó" in text, True)


def test_a_window_ends_by_its_census_and_not_by_the_clock(account: Cuenta) -> None:
    """The report of later knows nothing of the lives after the last measure."""
    account.mide(END - timedelta(seconds=1))
    says("KS2", "a census from before its end", account.says(END + 9 * DAY)[0], False)
    account.mide(END)
    says("KS2", "one of its end", account.says(END + 9 * DAY)[0], True)


@pytest.mark.parametrize("what", ["una de más", "una de menos", "otra cuenta"])
def test_the_folder_is_what_its_census_says(account: Cuenta, what: str) -> None:
    account.mide(END)
    file = account.folder / "vidas" / "r1.json"
    if what == "una de más":
        file.with_name("r9.json").write_text(file.read_text(encoding="utf-8"), encoding="utf-8")
    elif what == "una de menos":
        file.unlink()
    else:
        conn: Any = account
        with pytest.raises(c.ContrasteError):
            c.mide(account.folder, conn, 2, None, END)
        says("KS2", "it is not touched", account.says(END)[0], True)
        return
    says("KS2", what, c.main(["informe", str(account.folder)]), 2)
