"""The daily summary (``02`` §7.7.9): what it says of what it reads, and of what it cannot read.
Against PostgreSQL, with the role of the watchdog, in ``tests/db/test_resumen_db.py``.

The rule, as "PR14 | what failed", is of 02 §7.7.11."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.watchdog import resumen as module
from kbot.watchdog.__main__ import main
from kbot.watchdog.registro import Registro
from kbot.watchdog.resumen import DATOS, DiaPorLlegar, Resumen, guardar, redactar, resumir

DIA = date(2027, 1, 11)
T0 = datetime(2027, 1, 11, tzinfo=UTC)
END = T0 + timedelta(days=1)
NOW = END + timedelta(minutes=20)
SEC, MIN, HORA = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
STATE = {
    "strategy_mode": "activa",
    "daily_limit_until": "2027-01-12T00:00:00.000000Z",
    "halt_dd_since": None,
    "general_stop_since": None,
}
FOUND = {
    "account_blocks": ["limite_diario"],
    "valuation": {"e_market": "10123.4561"},
    "measures": {"loss": "31.2", "drawdown": "0.012345"},
}
ROWS: dict[str, list[tuple[Any, ...]]] = {
    module.ULTIMA: [(END + 19 * MIN, json.dumps({"evaluacion": FOUND}), json.dumps(STATE))],
    module.POSICIONES: [("FUTURES", "XBTUSDTM", -1, T0 + HORA)],
    module.PARADAS: [("watchdog", T0 + 2 * HORA, "aplicada:abc")],
    module.EVALUACIONES: [(END + MIN,), (END - MIN,), (T0 + 2 * HORA,), (T0 - 3 * HORA,)],
    module.PUENTE: [(T0 - 5 * HORA, 5700)],
    module.ALERTAS: [
        (END + SEC, "e", '{"motivo":"despues"}'),
        (T0 + 3 * HORA, "d", '{"motivo":"servicio_parado"}'),
        (T0 + 2 * HORA, "c", '{"bloqueo":"XBTUSDTM:ocupado"}'),
        (T0 + HORA, "b", '{"bloqueo":"ETHUSDTM:ocupado"}'),
        (T0 - HORA, "a", '{"motivo":"antes"}'),
    ],
    module.FALLIDOS: [("alerta:7",)],
    module.UNBOUNDED: [],
    module.EN_CONFLICTO: [],
    module.MARCAS: [
        (END + SEC, END),
        (T0 + 9 * HORA, T0 + 9 * HORA - 2 * SEC),
        (T0 + 5 * SEC, T0 + 3 * SEC),
        (T0 - HORA, T0 - HORA - SEC),
    ],
    module.SESIONES: [("svc-risk", 2)],
    module.COMISIONES: [(T0 + timedelta(hours=4, minutes=20),)],
}


CUENTA, PUENTE = "Evaluaciones de la cuenta", "Evaluaciones del puente"
ESPERA, PARADAS, MARCA = "Espera al propietario", "Paradas puestas", "Mayor edad de la marca"
GAP = "el mayor hueco del día"
NOBODY = "no disponible (NoDisponible: nadie ha evaluado la cuenta todavía)"


def check(good: bool, what: str) -> None:
    assert good, f"PR14 | {what}"


@contextmanager
def nothing_out(what: str) -> Iterator[None]:
    """Nothing that fails takes the summary with it."""
    try:
        yield
    except Exception as error:
        raise AssertionError(f"PR14 | {what}: {type(error).__name__}: {error}") from error


class Base:
    """A connection that has ``rows`` and refuses the queries of ``broken``."""

    def __init__(self, rows: dict[str, list[Any]], broken: frozenset[str] = frozenset()) -> None:
        self.rows, self.broken = rows, broken

    def execute(self, sql: str, _given: dict[str, Any]) -> Base:
        if sql in self.broken:
            raise psycopg.errors.QueryCanceled("canceling statement (simulated)\nmore")
        self.found = self.rows[sql]
        return self

    def fetchall(self) -> list[Any]:
        return self.found


@pytest.fixture(scope="module")
def registro(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("registro")
    Registro(folder, lambda: T0).anotar("fallo", {"unidad": "svc-risk"})
    return folder


def summary(
    registro: Path,
    broken: frozenset[str] = frozenset(),
    cadencia: Callable[[], timedelta] = lambda: 15 * SEC,
    at: datetime = NOW,
    **rows: list[Any],
) -> Resumen:
    given = ROWS | {getattr(module, name): found for name, found in rows.items()}
    base: Any = Base(given, broken)
    return Resumen(base, 1, DIA, registro, cadencia, at)


def said(resumen: Resumen) -> dict[str, str]:
    """Each thing of the text by its title, with its lines of below."""
    with nothing_out("no summary"):
        text, _ = redactar(resumen)
    out: dict[str, str] = {}
    title = ""
    for line in text.splitlines()[1:]:
        if line.startswith("  "):
            out[title] += "\n" + line
        else:
            title, _, first = line.partition(": ")
            check(title not in out, f"{title}, twice")
            out[title] = first
    return out


def test_what_it_says_of_a_day(registro: Path) -> None:
    text, whole = redactar(summary(registro))
    check(whole, f"something is missing: {text}")
    last = Registro(registro, lambda: T0).lineas()
    expected = {
        "Estado": "modo activa; bloqueos: limite_diario (evaluado 2027-01-12 00:19:00)",
        "Equity": "10.123,46 USDT; pérdida del día 31,20; caída desde el pico 1,23 %",
        "Posiciones": "1 abiertas\n  FUTURES XBTUSDTM corta, desde 2027-01-11 01:00:00",
        "Paradas puestas": "2\n  limite_diario hasta 2027-01-12 00:00:00"
        "\n  watchdog desde 2027-01-11 02:00:00 (aplicada:abc)",
        "Espera al propietario": "1 cosas\n  eventos fallidos: 1 (alerta:7)",
        # of 00:00 to 02:00, to 23:59 and to the end
        "Evaluaciones de la cuenta": "2; el mayor hueco del día, 79.140,0 s",
        "Evaluaciones del puente": "5700 hechas y 60 perdidas, de 5760",
        "Alertas del día": "3\n  bloqueo ocupado: 2\n  servicio_parado: 1",
        # from 09:00 on nobody declared another one: the day ends with one of 15 h and 2 s
        "Mayor edad de la marca": "54.002,0 s",
        "Arranques y reconexiones": "svc-risk 2, svc-broker 0, svc-watchdog 0",
        "Comisiones": "última captura, 2027-01-11 04:20:00",
        "Última huella del registro": f"{list(last)[-1].huella} en registro-1.jsonl",
    }
    found = said(summary(registro))
    for title, first in expected.items():
        check(found[title] == first, f"{title}: {found[title]}")
    check(set(found) == set(expected), f"its titles: {set(found) ^ set(expected)}")
    check(text.startswith("kbot, resumen del 2027-01-11 (UTC), cuenta 1"), text[:80])


@pytest.mark.parametrize(
    ("key", "payload", "kind"),
    [
        ("watchdog:ab", {"actuacion": "ab", "estado": "aplicada", "causa": "riesgo_parado"},
         "actuación del watchdog, aplicada"),
        ("watchdog:ab:conflicto", {"actuacion": "ab", "estado": "en_conflicto", "motivo": "x"},
         "actuación del watchdog, en_conflicto"),
        ("parada:7", {"parada": "parametros", "causa": "otro conjunto"}, "parada parametros"),
        ("proceso:svc-broker:1:vida:f0:LockNotAvailable", {"que": "vida:f0", "error": "x"},
         "avería en vida"),
        ("fallido:c1", {"evento": "c1"}, "evento fallido"),
        ("efecto:1:alerta:capa:motivos:e", {"motivos": {}}, "motivos de la evaluación"),
        ("efecto:1:alerta_liquidacion:liquidacion:f0:incumple:9#e", {},
         "liquidación que incumple"),
        ("efecto:1:alerta_liquidacion:liquidacion:f0:cumple:9#e", {},
         "liquidación que vuelve a cumplir"),
        ("de:otro", {}, "otra"),
    ],
)  # fmt: skip
def test_each_alert_by_its_kind(
    registro: Path, key: str, payload: dict[str, Any], kind: str
) -> None:
    found = said(summary(registro, ALERTAS=[(T0 + HORA, key, json.dumps(payload))]))
    check(found["Alertas del día"] == f"1\n  {kind}: 1", found["Alertas del día"])


@given(broken=st.sets(st.sampled_from(sorted(ROWS))))
@settings(max_examples=100, deadline=None)
def test_what_cannot_be_read_is_said_and_takes_nothing_else(
    registro: Path, broken: set[str]
) -> None:
    uses = {
        "Estado": {module.ULTIMA},
        "Equity": {module.ULTIMA},
        "Posiciones": {module.POSICIONES},
        "Paradas puestas": {module.PARADAS, module.ULTIMA},
        "Espera al propietario": {
            module.FALLIDOS,
            module.UNBOUNDED,
            module.EN_CONFLICTO,
            module.PARADAS,
            module.ULTIMA,
        },
        "Evaluaciones de la cuenta": {module.EVALUACIONES},
        "Evaluaciones del puente": {module.PUENTE},
        "Alertas del día": {module.ALERTAS},
        "Mayor edad de la marca": {module.MARCAS},
        "Arranques y reconexiones": {module.SESIONES},
        "Comisiones": {module.COMISIONES},
        "Última huella del registro": set(),
    }
    whole = said(summary(registro))
    found = said(summary(registro, frozenset(broken)))
    check(set(found) == set(whole), f"a line is not there: {set(whole) - set(found)}")
    for title, needs in uses.items():
        lost = "no disponible (QueryCanceled: canceling statement (simulated))"
        expected = lost if needs & broken else whole[title]
        check(found[title] == expected, f"{title} without {needs & broken}: {found[title]}")
    check(redactar(summary(registro, frozenset(broken)))[1] == (not broken), "whether whole")


def test_nothing_of_the_base_is_a_zero_when_there_is_no_base(tmp_path: Path) -> None:
    empty = Resumen(None, 1, DIA, tmp_path, lambda: 15 * SEC, NOW)
    found = said(empty)
    check(len(found) == len(DATOS), f"its lines: {found}")
    for title, line in found.items():
        check(line.startswith("no disponible ("), f"{title}: {line}")


@pytest.mark.parametrize(
    ("rows", "title", "expected"),
    [
        ({"EVALUACIONES": [(T0 - HORA,)]}, CUENTA, f"0; {GAP}, 86.400,0 s"),
        # without anything before, what is said is only from the first one on (F5E6B-04)
        ({"EVALUACIONES": []}, CUENTA, "0; ninguna antes"),
        ({"EVALUACIONES": [(END - HORA,)]}, CUENTA,
         "1; ninguna antes de 2027-01-11 23:00:00; el mayor hueco desde ella, 3.600,0 s"),
        ({"EVALUACIONES": [(END - HORA,), (T0 - SEC,)]}, CUENTA, f"1; {GAP}, 82.800,0 s"),
        ({"EVALUACIONES": [(END - HORA,), (T0,)]}, CUENTA, f"2; {GAP}, 82.800,0 s"),
        ({"PUENTE": [(END - MIN, 3)]}, PUENTE,
         "3 hechas y 1 perdidas, de 4; ninguna antes de 2027-01-11 23:59:00"),
        ({"PUENTE": [(T0, 5760)]}, PUENTE, "5760 hechas y 0 perdidas, de 5760"),
        ({"PUENTE": [(None, 0)]}, PUENTE, "ninguna todavía"),
        ({"PUENTE": [(END, 0)]}, PUENTE, "ninguna todavía"),
        ({"MARCAS": []}, MARCA, "ninguna marca todavía"),
        ({"MARCAS": [(T0 - HORA, T0 - HORA - SEC)]}, MARCA, "90.001,0 s"),
        ({"MARCAS": [(END - SEC, END - 2 * SEC), (T0 + 9 * SEC, T0), (T0 - SEC, T0 - 3 * SEC)]},
         MARCA, "86.399,0 s"),
        ({"MARCAS": [(T0 + k * HORA, T0 + k * HORA - 2 * SEC) for k in range(23, 11, -1)]}, MARCA,
         "sin marca hasta 2027-01-11 12:00:00; la mayor edad desde ella, 3.602,0 s"),
        ({"MARCAS": [(T0 + k * HORA, T0 + k * HORA - 2 * SEC) for k in range(23, -1, -1)]}, MARCA,
         "3.602,0 s"),
        ({"ALERTAS": []}, "Alertas del día", "0"),
        # both of the first instant of the day, and not that of the next one
        ({"ALERTAS": [(END, "d", '{"motivo":"x"}'), (T0, "c", '{"motivo":"x"}'),
                      (T0, "b", '{"motivo":"x"}'), (T0 - SEC, "a", '{"motivo":"x"}')]},
         "Alertas del día", "2\n  x: 2"),
        ({"PARADAS": [], "FALLIDOS": [(f"e{k}",) for k in range(23)]}, ESPERA,
         f"1 cosas\n  eventos fallidos: 23 ({', '.join(f'e{k}' for k in range(20))} y 3 más)"),
        ({"PARADAS": [], "FALLIDOS": []}, ESPERA, "nada"),
        ({"PARADAS": [("pausa_propietario", T0, "x")], "FALLIDOS": []}, ESPERA,
         "1 cosas\n  paradas: 1 (pausa_propietario)"),
        ({"UNBOUNDED": [("r1",)], "EN_CONFLICTO": [("a1",), ("a2",)], "FALLIDOS": []},
         ESPERA, "2 cosas\n  resultados sin cota: 1 (r1)"
         "\n  actuaciones del watchdog en conflicto: 2 (a1, a2)"),
        ({"COMISIONES": [(None,)]}, "Comisiones", "ninguna captura"),
        ({"ULTIMA": []}, "Estado", NOBODY),
        ({"ULTIMA": []}, PARADAS, "1\n  watchdog desde 2027-01-11 02:00:00 (aplicada:abc)"),
    ],
)  # fmt: skip
def test_the_edges_of_a_day(
    registro: Path, rows: dict[str, list[Any]], title: str, expected: str
) -> None:
    found = said(summary(registro, **rows))[title]
    check(found == expected, f"{title}: {found}")


def test_a_day_that_has_not_ended_is_said_until_now(registro: Path) -> None:
    """What is to come is neither a gap, nor lost, nor the age of a mark."""
    now = T0 + 9 * HORA + MIN
    given: dict[str, Any] = {"at": now, "PUENTE": [(T0 - HORA, 2164)]}
    given["EVALUACIONES"] = [(now - 2 * MIN,), (T0 + HORA,), (T0 - HORA,)]
    text, _ = redactar(summary(registro, **given))
    check(text.partition("\n")[0].endswith(" 09:01:00, sin acabar el día"), text[:120])
    found = said(summary(registro, **given))
    check(found[CUENTA] == f"2; {GAP}, 28.740,0 s", found[CUENTA])
    check(found[PUENTE] == "2164 hechas y 0 perdidas, de 2164", found[PUENTE])
    check(found[MARCA] == "32.397,0 s", found[MARCA])
    ended = redactar(summary(registro, at=END))[0].partition("\n")[0]
    check(ended.endswith("hecho el 2027-01-12 00:00:00"), ended)


@pytest.mark.parametrize("days", [1, 2, 400])
def test_a_day_that_has_not_begun_has_no_summary(
    registro: Path, tmp_path: Path, days: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing of it has passed: no age, no gap and no file, whoever asks for it (F5E6B-07)."""

    def refused() -> psycopg.Connection:
        raise AssertionError("PR14 | the base is asked about a day to come")

    for at in (T0 + days * 24 * HORA - timedelta(microseconds=1), T0 + 12 * HORA):
        day = DIA + timedelta(days=days)
        try:
            resumir(refused, 1, day, registro, tmp_path, lambda: SEC, at)
        except DiaPorLlegar as error:
            check(f"el {day} no ha empezado" in str(error), str(error))
        else:
            check(False, f"the summary of {day}, at {at}")
    text = ["--registro", str(registro), "resumen", "--cuenta", "1", "--carpeta", str(tmp_path)]
    asked = datetime.now(UTC).date() + timedelta(days=days)
    check(main([*text, "--dia", asked.isoformat()]) == 2, "the program makes it")
    check(f"el {asked} no ha empezado" in capsys.readouterr().err, "it does not say why")
    check(not list(tmp_path.iterdir()), "a file is written")


def test_a_day_that_begins_now_has_nothing_yet(registro: Path) -> None:
    given: dict[str, Any] = {"at": T0, "MARCAS": [(T0 - SEC, T0 - 2 * SEC)]}
    given |= {"EVALUACIONES": [(T0 - SEC,)], "PUENTE": [(T0 - HORA, 0)]}
    with nothing_out("the day that begins now"):
        found = said(summary(registro, **given))
    check(found[MARCA] == "2,0 s", found[MARCA])
    check(found[PUENTE] == "0 hechas y 0 perdidas, de 0", found[PUENTE])


def test_an_evaluation_without_its_value_has_no_equity(registro: Path) -> None:
    for value in (None, {"e_market": None}):
        record = json.dumps({"evaluacion": FOUND | {"valuation": value}})
        found = said(summary(registro, ULTIMA=[(END, record, json.dumps(STATE))]))
        check(found["Equity"].startswith("no disponible"), found["Equity"])
        check(found["Estado"].startswith("modo activa"), found["Estado"])


def test_more_rows_than_it_reads_are_not_a_day(
    registro: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the limit in the middle of the day, the rest of it was not read."""
    monkeypatch.setattr(module, "FILAS", 2)
    title = "Evaluaciones de la cuenta"
    cut = said(summary(registro, EVALUACIONES=[(END - MIN,), (T0,)]))[title]
    check(cut.startswith("no disponible"), cut)
    whole = said(summary(registro, EVALUACIONES=[(END - MIN,), (T0 - SEC,)]))[title]
    check(whole.startswith("1;"), whole)


def test_a_broken_register_and_a_configuration_that_is_not_there_are_said(
    registro: Path, tmp_path: Path
) -> None:
    file = next(registro.glob("*.jsonl"))
    (tmp_path / file.name).write_bytes(file.read_bytes() + b'{"no": 1}\n{"no": 2}\n')

    def missing() -> timedelta:
        raise OSError("no config (simulated)")

    found = said(summary(tmp_path, cadencia=missing))
    check("ROTURA" in found["Última huella del registro"], found["Última huella del registro"])
    check(found["Evaluaciones del puente"].startswith("no disponible (OSError"), "a guess")


def test_the_file_of_the_day_is_written_with_or_without_a_base(
    registro: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused() -> psycopg.Connection:
        raise psycopg.OperationalError("connection refused (simulated)")

    with nothing_out("without a base"):
        whole = resumir(refused, 1, DIA, registro, tmp_path, lambda: SEC, NOW)
    file = tmp_path / "2027-01-11.txt"
    check(not whole, "without a base, and whole")
    text = file.read_text(encoding="utf-8")
    check(text == capsys.readouterr().out, "the journal and the file are not the same")
    check(text.count("no disponible") == len(DATOS) - 1, text)
    guardar(tmp_path, DIA, "otro\n")
    check(file.read_text(encoding="utf-8") == "otro\n", "the last one does not stay")
    check([p.name for p in tmp_path.iterdir()] == ["2027-01-11.txt"], "something else is left")


def test_the_file_of_a_day_is_whole_or_the_one_of_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guardar(tmp_path, DIA, "entero\n")

    def full(_file: int) -> None:
        raise OSError("no space left (simulated)")

    monkeypatch.setattr(module.os, "fsync", full)
    with pytest.raises(OSError, match="simulated"):
        guardar(tmp_path, DIA, "a medias")
    text = (tmp_path / "2027-01-11.txt").read_text(encoding="utf-8")
    check(text == "entero\n", f"what is left of the day: {text}")
