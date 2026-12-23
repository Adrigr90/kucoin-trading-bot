"""The public trade tape as evidence of the minutes without trades (02 §6.11.13, rule B): the
summary read whole or refused, the interruptions common to the contracts, and what the tape
accredits against the history being calibrated, with the traces of F4E4-22 to F4E4-25."""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from kbot.history.coverage import Presence
from tools.calibracion import cinta
from tools.calibracion.cinta import Cinta, CintaNoValida, Dia, Interrupcion, Racha, acreditar
from tools.calibracion.desarrollo import SOURCE, Serie
from tools.calibracion.lector import VENTANAS
from tools.calibracion.medidas import Punto, Vela, puntos, range_samples

F = Fraction
WINDOW = VENTANAS[SOURCE]
FIRST = WINDOW.inicio.date()
OWN = "SOLUSDTM"
DAY = cinta.DIA
ABSENT = Presence.AUSENTE


def flat(price: int) -> Vela:
    return Vela(F(price), F(price), F(price))


HUNDRED = flat(100)


def serie(
    days: int,
    gone: Iterable[int] = (),
    *,
    other: Mapping[int, Presence] | None = None,
    still: Iterable[int] = (),
    candles: Mapping[int, Vela] | None = None,
    opened: int = 0,
) -> Serie:
    """Whole days of flat candles at 100 but for the minutes ``gone`` (absent), those of
    ``other`` in their state, those of volume 0 (``still``) and the ones before the opening."""
    size = days * DAY
    state = [Presence.PRESENTE] * size
    own: list[Vela | None] = [HUNDRED] * size
    traded = [True] * size
    for i, candle in (candles or {}).items():
        own[i] = candle
    for i, found in (*((i, ABSENT) for i in gone), *(other or {}).items()):
        state[i], own[i], traded[i] = found, None, False
    for i in still:
        traded[i] = False
    own[:opened], traded[:opened] = [None] * opened, [False] * opened
    return Serie(own, [i < opened for i in range(size)], 0, state, traded)


def tape(of: Serie, contract: str = OWN, **changes: Any) -> Cinta:
    """The tape that agrees with a series: a trade in each minute with volume. ``extra``: also
    in these; ``without``: not in these; ``days``: these days are as said, or not there."""
    marks = list(of.traded)
    for i in changes.get("extra", ()):
        marks[i] = True
    for i in changes.get("without", ()):
        marks[i] = False
    days: dict[date, Dia] = {
        FIRST + timedelta(n): Dia(marks[start : start + DAY], None)
        for n, start in enumerate(range(0, len(marks), DAY))
    }
    for n, day in changes.get("days", {}).items():
        if day is None:
            del days[FIRST + timedelta(n)]
        else:
            days[FIRST + timedelta(n)] = day
    return Cinta("0" * 64, {}, {contract: days})


def silent(found: cinta.Acreditacion) -> list[int]:
    return [i for i, quiet in enumerate(found.silencios) if quiet]


# the summary ----------------------------------------------------------------------------------


def test_the_name_of_the_reference_in_the_tape_is_another() -> None:
    day = date(2025, 1, 2)
    base = "https://historical-data.kucoin.com/data/futures/daily/trades"
    assert cinta.direccion("XBTUSDTM", day) == f"{base}/BTCUSDTM/BTCUSDTM-trades-2025-01-02.zip"
    assert cinta.direccion("SOLUSDTM", day) == f"{base}/SOLUSDTM/SOLUSDTM-trades-2025-01-02.zip"


def test_the_map_keeps_the_minutes_with_trades() -> None:
    assert cinta.mapa([]) == "0" * 360
    assert cinta.mapa([0]) == "8" + "0" * 359
    assert cinta.mapa([1439]) == "0" * 359 + "1"
    assert cinta.marcas(cinta.mapa([0, 5])) == [True, *[False] * 4, True, *[False] * 1434]
    rng = random.Random(5)
    for size in (1, 700, 1440):
        minutes = set(rng.sample(range(DAY), size))
        marks = cinta.marcas(cinta.mapa(minutes))
        assert len(marks) == DAY and {i for i, mark in enumerate(marks) if mark} == minutes
    for wrong in (-1, 1440):
        with pytest.raises(ValueError, match="not a minute"):
            cinta.mapa([wrong])


def entry(contract: str, day: str, minutes: Iterable[int], **changes: Any) -> dict[str, Any]:
    marks = sorted(minutes)
    return {
        "url": cinta.direccion(contract, date.fromisoformat(day)),
        "bytes": 10,
        "md5_publicado": "a" * 32,
        "md5": "a" * 32,
        "operaciones": len(marks) * 3,
        "mapa": cinta.mapa(marks),
        "causa": None,
    } | changes


NOTHING = {"operaciones": None, "mapa": None}


def summary() -> dict[str, Any]:
    return {
        "formato": cinta.FORMATO,
        "ventana": {"inicio": WINDOW.inicio.isoformat(), "fin": WINDOW.fin.isoformat()},
        "contratos": ["ETHUSDTM", "XBTUSDTM"],
        "descarga": "2026-12-24T10:00:00+00:00",
        "commit": "a" * 40,
        "dias": {
            "ETHUSDTM": {
                "2024-11-19": entry("ETHUSDTM", "2024-11-19", [0, 7]),
                "2025-05-01": entry(
                    "ETHUSDTM", "2025-05-01", [], causa="sin_suma", md5_publicado=None, **NOTHING
                ),
            },
            "XBTUSDTM": {"2026-01-31": entry("XBTUSDTM", "2026-01-31", [])},
        },
    }


def written(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "cinta.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_a_summary_is_read_with_its_days(tmp_path: Path) -> None:
    path = written(tmp_path, summary())
    found = cinta.leer(path)
    assert found.dias == {
        "ETHUSDTM": {
            date(2024, 11, 19): Dia([i in (0, 7) for i in range(DAY)], None),
            date(2025, 5, 1): Dia(None, "sin_suma"),
        },
        "XBTUSDTM": {date(2026, 1, 31): Dia([False] * DAY, None)},  # not one trade in the day
    }
    assert set(found.cabecera) == {"formato", "ventana", "contratos", "descarga", "commit"}
    import hashlib

    assert found.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


def edited(change: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    data = summary()
    change(data)
    return data


def of_a_day(**changes: Any) -> Callable[[dict[str, Any]], object]:
    return lambda data: data["dias"]["ETHUSDTM"]["2024-11-19"].update(changes)


REFUSED: dict[str, Callable[[dict[str, Any]], object]] = {
    "otro formato": lambda d: d.update(formato="kbot cinta de operaciones de Futures 2"),
    "sin una clave": lambda d: d.pop("descarga"),
    "con otra clave": lambda d: d.update(historico="x"),
    "otra ventana": lambda d: d["ventana"].update(fin="2026-02-02T00:00:00+00:00"),
    "sin su commit": lambda d: d.update(commit="abc"),
    "una hora sin zona": lambda d: d.update(descarga="2026-12-24T10:00:00"),
    "contratos sin orden": lambda d: d["contratos"].reverse(),
    "un contrato repetido": lambda d: d["contratos"].insert(0, "ETHUSDTM"),
    "un contrato sin días": lambda d: d["dias"].pop("XBTUSDTM"),
    "días de otro contrato": lambda d: d["dias"].update(SOLUSDTM={}),
    "el día anterior a la ventana": lambda d: d["dias"]["ETHUSDTM"].update(
        {"2024-11-18": entry("ETHUSDTM", "2024-11-18", [])}
    ),
    "el día siguiente a la ventana": lambda d: d["dias"]["ETHUSDTM"].update(
        {"2026-02-01": entry("ETHUSDTM", "2026-02-01", [])}
    ),
    "un día escrito de otra forma": lambda d: d["dias"]["ETHUSDTM"].update(
        {"20250502": entry("ETHUSDTM", "2025-05-02", [])}
    ),
    "la entrada de otro contrato": of_a_day(url=cinta.direccion("SOLUSDTM", date(2024, 11, 19))),
    "la entrada de otro día": of_a_day(url=cinta.direccion("ETHUSDTM", date(2024, 11, 20))),
    "una entrada sin un campo": lambda d: d["dias"]["ETHUSDTM"]["2024-11-19"].pop("bytes"),
    "una entrada con otro campo": of_a_day(velas=0),
    "una entrada que no lo es": lambda d: d["dias"]["ETHUSDTM"].update({"2024-11-19": None}),
    "una suma que no lo es": of_a_day(md5="A" * 32, md5_publicado="A" * 32),
    "un mapa con otra suma": of_a_day(md5="b" * 32),
    "un mapa sin suma": of_a_day(md5=None, md5_publicado=None),
    "un mapa más corto": of_a_day(mapa="0" * 359),
    "un mapa en mayúsculas": of_a_day(mapa="A" + "0" * 359),
    "un mapa que falta": of_a_day(mapa=None),
    "sin cuántas operaciones": of_a_day(operaciones=None),
    "cuántas, que no es un entero": of_a_day(operaciones=True, mapa=cinta.mapa([3])),
    "menos operaciones que minutos": of_a_day(operaciones=1),
    "operaciones sin minutos": of_a_day(mapa="0" * 360),
    "minutos sin operaciones": of_a_day(operaciones=0),
    "una causa desconocida": of_a_day(causa="otra", **NOTHING),
    "una causa con su mapa": of_a_day(causa="fila_ilegible", operaciones=None),
    "una causa con operaciones": of_a_day(causa="fila_ilegible", mapa=None),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_summary_that_does_not_say_what_it_should_is_refused(tmp_path: Path, case: str) -> None:
    with pytest.raises(CintaNoValida):
        cinta.leer(written(tmp_path, edited(REFUSED[case])))


#: What the download leaves of a file with each outcome: its sizes, its sum and the published.
A, B = "a" * 32, "b" * 32
OF_A_FILE: dict[str | None, tuple[tuple[int | None, ...], str | None, str | None]] = {
    None: ((1, 10), A, A),
    "sin_archivo": ((None,), None, None),
    "sin_suma": ((0, 1, 10), A, None),
    "suma_distinta": ((0, 1, 10), A, B),
    "fila_ilegible": ((0, 1, 10), A, A),
    "de_otro_dia": ((1, 10), A, A),
}


def reads(tmp_path: Path, causa: str | None, **file: Any) -> bool:
    change = of_a_day(causa=causa, **file, **(NOTHING if causa else {}))
    try:
        cinta.leer(written(tmp_path, edited(change)))
    except CintaNoValida:
        return False
    return True


def test_the_size_and_the_sums_are_those_of_the_outcome(tmp_path: Path) -> None:
    """F4E4-28: every size, own sum and published sum, with every outcome."""
    assert set(OF_A_FILE) == {None, *cinta.CAUSAS}
    for causa, (sizes, own, published) in OF_A_FILE.items():
        kinds = {(type(size), size) for size in sizes}
        for size in (None, -1, 0, 1, 10, True, False, 1.0, "10", [10], {"bytes": 10}):
            right = not isinstance(size, list | dict) and (type(size), size) in kinds
            for one in (None, A):
                for other in (None, A, B):
                    expected = right and (one, other) == (own, published)
                    found = reads(tmp_path, causa, bytes=size, md5=one, md5_publicado=other)
                    assert found == expected, (causa, size, one, other)


def test_what_is_not_a_summary_is_refused(tmp_path: Path) -> None:
    for data in ([], "x", None, {}):
        with pytest.raises(CintaNoValida):
            cinta.leer(written(tmp_path, data))
    path = tmp_path / "roto.json"
    path.write_bytes(json.dumps(summary()).encode()[:-5])
    with pytest.raises(CintaNoValida):
        cinta.leer(path)


# the interruptions common to the contracts -------------------------------------------------------


def test_the_runs_of_minutes_without_a_candle() -> None:
    marks = [True, True, False, True, False, False, True]
    assert cinta.rachas(marks) == [Racha(0, 1), Racha(3, 3), Racha(6, 6)]
    assert [r.minutos for r in cinta.rachas(marks)] == [2, 1, 1]
    assert cinta.rachas([False] * 3) == [] == cinta.rachas([])


def test_what_the_reference_cannot_rule_out_is_an_interruption() -> None:
    size = 2 * DAY
    five, six = range(100, 105), range(200, 206)
    found = cinta.interrupciones(serie(2, [*five, *six]))
    assert found == [Interrupcion(Racha(200, 205), ("mas_de_5_minutos",))]
    for state in Presence:  # any other state without a candle, even for a minute
        found = cinta.interrupciones(serie(2, [299, 301], other={300: state}))
        want = [] if state is ABSENT else [Interrupcion(Racha(299, 301), ("estado_no_ausente",))]
        assert found == want, state
    for edge in (0, size - 1):
        found = cinta.interrupciones(serie(2, [edge, 700]))
        assert found == [Interrupcion(Racha(edge, edge), ("borde_de_la_ventana",))]
    assert cinta.interrupciones(serie(2, [1, size - 2])) == []
    (whole,) = cinta.interrupciones(
        serie(2, other=dict.fromkeys(range(size), Presence.NO_DESCARGADO))
    )
    assert whole.motivos == ("mas_de_5_minutos", "estado_no_ausente", "borde_de_la_ventana")
    with pytest.raises(CintaNoValida, match="no_elegible"):
        cinta.interrupciones(serie(2, opened=1))


# what the tape accredits ------------------------------------------------------------------------


def test_an_absent_minute_without_trades_in_the_tape_had_none() -> None:
    gone = [10, 11, 12, 500]
    of = serie(2, gone)
    found = acreditar(OWN, of, tape(of), [])
    assert silent(found) == gone and found.aplica
    given = puntos(of.con_silencios(found.silencios))
    assert all(p is not None for p in given)
    assert given[12] == Punto(F(100), F(100), (F(100),), "B")
    assert found.cifras == {
        "aplica": True,
        "por_que_no": [],
        "dias_con_ausente": 1,
        "dias_validos": 1,
        "dias_no_validos": {},
        "ausentes": 4,
        "acreditados": 4,
        "con_operaciones": 0,
        "en_dia_no_valido": 0,
        "en_racha_larga": 0,
        "cerca_de_interrupcion": 0,
        "racha_acreditada_mas_larga": 3,
    }


def spread(n: int, first: int = 0) -> list[int]:
    """``n`` absent minutes, each alone, from a minute on: they only make the 1 % bigger."""
    return [first + 2 * i for i in range(n)]


def test_a_jump_that_does_not_come_back_is_not_taken_for_silence() -> None:
    # F4E4-22: 100, four minutes without candles, and 110 from then on. The tape has the trade of
    # the jump in the second of the four: the history lost its candle
    more = spread(97, DAY)  # with these, one minute with trades is not more than the 1 %
    after = {i: flat(110) for i in range(24, DAY)}
    of = serie(2, [20, 21, 22, 23, *more], candles=after)
    found = acreditar(OWN, of, tape(of, extra=[21]), [])
    assert found.aplica and found.cifras["con_operaciones"] == 1
    assert silent(found) == [20, 22, 23, *more]
    given = puntos(of.con_silencios(found.silencios))
    assert [i for i in range(30) if given[i] is None] == [21, 22, 23]  # nobody knows since when
    # and if the tape had not seen it, the jump would appear in the candle after them
    blind = acreditar(OWN, of, tape(of), [])
    assert all(puntos(of.con_silencios(blind.silencios))[:30])


def test_a_day_that_does_not_agree_accredits_nothing_of_it() -> None:
    """Each reason, and the 1 % of the days: exactly it, and just more."""
    n = 5  # the day that is wrong
    gone = [d * DAY + 30 for d in range(100)]
    of = serie(100, gone)
    trades = tape(of).dias[OWN][FIRST].marcas
    assert trades is not None
    cases: dict[str, dict[str, Any]] = {
        "vela_sin_operaciones": {"without": [n * DAY + 700]},
        "no_esta_en_el_resumen": {"days": {n: None}},
    } | {cause: {"days": {n: Dia(None, cause)}} for cause in cinta.CAUSAS}
    for cause, change in cases.items():
        found = acreditar(OWN, of, tape(of, **change), [])
        assert found.aplica, cause  # 1 of 100
        assert silent(found) == [i for i in gone if i // DAY != n], cause
        assert found.cifras["dias_no_validos"] == {cause: 1}
        assert found.cifras["en_dia_no_valido"] == 1 and found.cifras["dias_validos"] == 99
        # with a day less with some absent minute, one bad is more than the 1 %
        less = serie(100, gone[:-1])
        none = acreditar(OWN, less, tape(less, **change), [])
        assert not none.aplica and silent(none) == [], cause
        assert none.cifras["por_que_no"] == ["dias_no_validos"]
        assert none.cifras["racha_acreditada_mas_larga"] == 0
    # a candle of volume 0 has no trades, and says nothing against the tape
    quiet = serie(100, gone, still=[n * DAY + 700])
    assert silent(acreditar(OWN, quiet, tape(quiet), [])) == gone
    # nor does a day without absent minutes, whatever its tape says
    whole = serie(3, [10])
    odd = tape(whole, days={1: None, 2: Dia(None, "sin_suma")})
    assert silent(acreditar(OWN, whole, odd, [])) == [10]


def test_the_limit_of_the_absent_minutes_with_trades() -> None:
    for how_many, applies in ((100, True), (99, False)):
        gone = spread(how_many, 10)
        of = serie(1, gone)
        found = acreditar(OWN, of, tape(of, extra=[gone[7]]), [])
        assert found.aplica is applies
        assert silent(found) == ([i for i in gone if i != gone[7]] if applies else [])
        assert found.cifras["por_que_no"] == ([] if applies else ["ausentes_con_operaciones"])
    # both limits at once, and the same contract without any absent minute
    gone = [10, DAY + 10]
    of = serie(2, gone)
    found = acreditar(OWN, of, tape(of, extra=[10], days={1: None}), [])
    assert found.cifras["por_que_no"] == ["dias_no_validos", "ausentes_con_operaciones"]
    none = serie(2)
    found = acreditar(OWN, none, tape(none), [])
    assert found.aplica and found.cifras["ausentes"] == found.cifras["dias_con_ausente"] == 0


def test_the_validation_is_of_the_history_being_calibrated() -> None:
    # F4E4-24: the same summary, with trades in the minute 0 and none in the 1
    one = serie(1, [1])
    same = tape(one)
    assert silent(acreditar(OWN, one, same, [])) == [1]
    # another history that has a candle with volume in the minute 1, and none in the 2
    other = serie(1, [2])
    found = acreditar(OWN, other, same, [])
    assert silent(found) == [] and found.cifras["dias_no_validos"] == {"vela_sin_operaciones": 1}
    # the tape of another contract, or of other days, is not of this one
    assert silent(acreditar(OWN, one, tape(one, "ETHUSDTM"), [])) == []
    late = Cinta("", {}, {OWN: {FIRST + timedelta(1): same.dias[OWN][FIRST]}})
    assert silent(acreditar(OWN, one, late, [])) == []


# the doubtful runs (F4E4-23) --------------------------------------------------------------------


def test_a_run_near_an_interruption_is_left_out_whole() -> None:
    # the counterexample of the review: the reference without candles from 10 to 15, and the
    # other one from 4 to 15. None of the twelve gives a sample, and the anchor is cut in the 4
    at = DAY  # away from the edge of the window
    common = cinta.interrupciones(serie(3, range(at + 10, at + 16)))
    of = serie(3, range(at + 4, at + 16))
    found = acreditar(OWN, of, tape(of), common)
    assert found.aplica and silent(found) == []
    assert found.cifras["cerca_de_interrupcion"] == 12
    given = puntos(of.con_silencios(found.silencios))
    assert [i - at for i, p in enumerate(given) if p is None] == list(range(4, 16))


@pytest.mark.parametrize(
    ("first", "last", "near"),
    [
        (937, 939, False),  # 61 minutes before it
        (937, 940, True),  # 60
        (900, 999, True),  # until it begins
        (940, 940, True),
        (990, 1002, True),  # begins before
        (1002, 1004, True),  # inside
        (1003, 1020, True),  # ends after
        (995, 1010, True),  # around it
        (1065, 1066, True),  # 60 minutes after it
        (1066, 1070, False),  # 61
    ],
)
def test_the_reach_of_an_interruption(first: int, last: int, near: bool) -> None:
    common = [Interrupcion(Racha(1000, 1005), ("mas_de_5_minutos",))]
    alone = 200
    of = serie(1, [alone, *range(first, last + 1)])
    found = acreditar(OWN, of, tape(of), common)
    run = list(range(first, last + 1))
    long = len(run) > 60
    assert silent(found) == ([alone] if near or long else [alone, *run])
    assert found.cifras["cerca_de_interrupcion"] == (len(run) if near else 0)


def test_a_run_of_more_than_an_hour_is_doubtful_by_itself() -> None:
    for minutes, accredited in ((60, True), (61, False)):
        run = list(range(300, 300 + minutes))
        of = serie(1, [100, *run])
        found = acreditar(OWN, of, tape(of), [])
        assert silent(found) == ([100, *run] if accredited else [100])
        assert found.cifras["en_racha_larga"] == (0 if accredited else 61)
        assert found.cifras["racha_acreditada_mas_larga"] == (60 if accredited else 1)


def test_the_other_states_are_of_the_run_and_are_not_accredited() -> None:
    for state in (Presence.NO_DESCARGADO, Presence.EN_CONFLICTO):
        of = serie(1, [10, 11, 13, 14], other={12: state})
        found = acreditar(OWN, of, tape(of), [])
        assert silent(found) == [10, 11, 13, 14], state
        given = puntos(of.con_silencios(found.silencios))
        # the anchor is lost in it, until the next candle
        assert [i for i, p in enumerate(given) if p is None] == [12, 13, 14], state
        # and it counts for the length of the run: 61 minutes with it
        long = serie(1, [*range(100, 130), *range(131, 161)], other={130: state})
        assert silent(acreditar(OWN, long, tape(long), [])) == [], state


def test_the_minutes_before_the_opening_are_of_no_run() -> None:
    opened = 2000
    run = list(range(opened, opened + 60))
    of = serie(2, run, opened=opened)
    found = acreditar(OWN, of, tape(of), [])
    assert silent(found) == run and found.cifras["ausentes"] == 60
    # but nobody traded before them: no sample until the first candle
    given = puntos(of.con_silencios(found.silencios))
    assert given.index(HUNDRED) == opened + 60 and not any(given[: opened + 60])


def by_days(
    of: Serie, marks: Cinta, common: Sequence[Interrupcion], contract: str = OWN
) -> list[bool]:
    """The minutes accredited, day after day, with the run open from one day to the next: what
    is waiting for the end of its run is decided when a candle comes, whatever its day."""
    out = [False] * len(of.candles)
    waiting: list[int] = []  # the run, not ended yet
    good: list[int] = []  # its minutes that the tape accredits

    def ended() -> None:
        near = any(
            waiting[0] - i.racha.hasta <= 60 and i.racha.desde - waiting[-1] <= 60 for i in common
        )
        if len(waiting) <= 60 and not near:
            for i in good:
                out[i] = True

    for n in range(len(of.candles) // DAY):
        day = marks.dias.get(contract, {}).get(FIRST + timedelta(n))
        tape_of_it = None if day is None else day.marcas
        serves = tape_of_it is not None and all(
            tape_of_it[m] for m in range(DAY) if of.traded[n * DAY + m]
        )
        for m in range(DAY):
            i = n * DAY + m
            if of.candles[i] is not None or of.excluded[i]:
                if waiting:
                    ended()
                waiting, good = [], []
                continue
            waiting.append(i)
            if of.states[i] is ABSENT and serves and tape_of_it and not tape_of_it[m]:
                good.append(i)
    if waiting:
        ended()
    return out


def test_a_run_across_midnight_is_one() -> None:
    # 40 minutes on each side: doubtful for its 80, though each day has less than an hour
    run = range(DAY - 40, DAY + 40)
    of = serie(2, run)
    assert silent(acreditar(OWN, of, tape(of), [])) == []
    short = serie(2, range(DAY - 30, DAY + 30))
    found = acreditar(OWN, short, tape(short), [])
    assert silent(found) == list(range(DAY - 30, DAY + 30))
    # and an interruption reaches it from the other day
    common = [Interrupcion(Racha(DAY + 80, DAY + 85), ("mas_de_5_minutos",))]
    assert silent(acreditar(OWN, short, tape(short), common)) == []


@pytest.mark.parametrize("seed", range(20))
def test_the_window_whole_and_day_by_day_say_the_same(seed: int) -> None:
    rng = random.Random(seed)
    days = 3
    size = days * DAY

    def runs(how_many: int, longest: int) -> set[int]:
        out: set[int] = set()
        for _ in range(how_many):
            # half of them around a midnight
            middle = rng.choice((rng.randrange(size), rng.randrange(1, days) * DAY))
            length = rng.randrange(1, longest)
            start = middle - rng.randrange(length)
            out.update(i for i in range(start, start + length) if 0 <= i < size)
        return out

    common = cinta.interrupciones(serie(days, runs(3, 12)))
    gone = runs(rng.randrange(20, 60), 70)
    odd = {
        i: rng.choice((Presence.NO_DESCARGADO, Presence.EN_CONFLICTO))
        for i in rng.sample(sorted(gone), 2)
    }
    opened = rng.choice((0, 0, 900))
    prices = {i: flat(rng.randrange(95, 106)) for i in range(size) if i not in gone}
    of = serie(days, gone - set(odd), other=odd, candles=prices, opened=opened)
    traded = [i for i in sorted(gone) if i >= opened][:1]
    marks = tape(of, extra=traded)
    found = acreditar(OWN, of, marks, common)
    assert found.aplica
    assert found.silencios == by_days(of, marks, common)
    # the samples too: each day with the minutes of the one before that its windows need
    given = puntos(of.con_silencios(found.silencios))
    for k in (1, 5, 60):
        whole = range_samples(given, of.excluded, k).muestras
        pieces: list[Fraction] = []
        for n in range(days):
            start = max(0, n * DAY - k)
            piece = slice(start, (n + 1) * DAY)
            pieces += range_samples(given[piece], of.excluded[piece], k).muestras
        assert whole == pieces, k


def test_the_accepted_risk_of_a_loss_that_both_share() -> None:
    # F4E4-25: 100 until the minute -1; in the 0 a trade at 110 that neither the candle nor the
    # tape has; from 1 to 59 there are none; in the 60 a flat candle comes back at 110. The run
    # is accredited whole: this test keeps what is not detected, it does not avoid it
    zero = 300
    after = {i: flat(110) for i in range(zero + 60, DAY)}
    of = serie(1, range(zero, zero + 60), candles=after)
    found = acreditar(OWN, of, tape(of), [])
    assert silent(found) == list(range(zero, zero + 60))
    true = [flat(100) if i < zero else flat(110) for i in range(DAY)]
    seen = range_samples(puntos(of.con_silencios(found.silencios)), [False] * DAY, 5).muestras
    real = range_samples(puntos(true), [False] * DAY, 5).muestras
    assert len(seen) == len(real) == DAY - 5
    differ = [t - zero for t, (a, b) in enumerate(zip(seen, real, strict=True), 1) if a != b]
    assert differ == [*range(-4, 1), *range(56, 61)]


def test_the_days_are_of_the_window() -> None:
    assert datetime(FIRST.year, FIRST.month, FIRST.day, tzinfo=UTC) == WINDOW.inicio
