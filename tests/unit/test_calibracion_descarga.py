"""The download of the trade tape (02 §6.11.13): what it asks for, what it says of each file,
and that it goes on where it stopped. Without network: KuCoin is a dictionary."""

from __future__ import annotations

import hashlib
import io
import json
import time
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from tools.calibracion import cinta, descargar_cinta
from tools.calibracion.desarrollo import SOURCE
from tools.calibracion.descargar_cinta import SinRed, bajar, descargar, dias_de, minutos, un_dia
from tools.calibracion.lector import VENTANAS

DAY = date(2025, 4, 15)
OPENING = int(datetime(2025, 4, 15, tzinfo=UTC).timestamp() * 1000)
HEAD = "trade_id,trade_time,price,size,side"
COMMIT = "c" * 40
WINDOW = VENTANAS[SOURCE]


def trade(at: int, price: str = "100.5", size: str = "3", side: str = "buy") -> str:
    """A trade, some milliseconds after the beginning of the day."""
    return f"{at + 7},{OPENING + at},{price},{size},{side}"


def packed(lines: Iterable[str], head: str = HEAD, *more: str) -> bytes:
    """A file of the tape: a CSV inside a ZIP; with ``more``, other files with it. Without the
    hour at which it is made, which would give it other bytes, and another MD5, each time."""
    out = io.BytesIO()
    inside = {"trades.csv": "\n".join([head, *lines]) + "\n"} | dict.fromkeys(more, "x")
    with zipfile.ZipFile(out, "w") as archive:
        for name, text in inside.items():
            archive.writestr(zipfile.ZipInfo(name), text, zipfile.ZIP_DEFLATED)
    return out.getvalue()


def digest(body: bytes) -> str:
    return hashlib.md5(body, usedforsecurity=False).hexdigest()


class KuCoin:
    """The files that exist, and how many times each address was asked for."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.asked: Counter[str] = Counter()

    def put(self, contract: str, day: date, body: bytes, said: str | None = "") -> None:
        url = cinta.direccion(contract, day)
        self.files[url] = body
        if said is not None:
            name = url.rsplit("/", 1)[1]
            self.files[f"{url}.CHECKSUM"] = (said or f"{digest(body)}  {name}\n").encode()

    def __call__(self, url: str) -> bytes | None:
        self.asked[url] += 1
        return self.files.get(url)


# one file ---------------------------------------------------------------------------------------


def test_the_minutes_of_the_trades_of_a_day() -> None:
    last = cinta.DIA * 60_000 - 1
    body = packed([trade(0), trade(59_999), trade(60_000, side="sell"), trade(last)])
    assert minutos(body, DAY) == (4, {0, 1, 1439})
    assert minutos(packed([]), DAY) == (0, set())  # a day without trades
    for other in (-1, last + 1):
        with pytest.raises(LookupError):
            minutos(packed([trade(0), trade(other)]), DAY)


def test_the_side_may_come_in_capitals() -> None:
    # 1,540 of the 61,342 rows of ADAUSDTM on 20 January 2026
    kucoin = KuCoin()
    kucoin.put("SOLUSDTM", DAY, packed([
        trade(0), trade(60_000, side="SELL"), trade(180_000, side="BUY")
    ]))  # fmt: skip
    found = un_dia("SOLUSDTM", DAY, kucoin)
    assert (found["causa"], found["operaciones"], found["mapa"]) == (None, 3, cinta.mapa([0, 1, 3]))


UNREADABLE: dict[str, Callable[[], bytes]] = {
    "no es un ZIP": lambda: b"<html>503</html>",
    "cortado": lambda: packed([trade(0)])[:-30],
    "vacío": lambda: b"",
    "sin cabecera": lambda: packed([], head=""),
    "dos archivos": lambda: packed([trade(0)], HEAD, "otro.csv"),
    "otra columna": lambda: packed([trade(0)], HEAD.replace("size", "amount")),
    "otro orden": lambda: packed([trade(0)], "trade_time,trade_id,price,size,side"),
    "una fila corta": lambda: packed([trade(0), f"9,{OPENING},100.5,3"]),
    "una hora que no lo es": lambda: packed([f"1,{OPENING}.5,100.5,3,buy"]),
    "sin hora": lambda: packed(["1,,100.5,3,buy"]),
    "sin identificador": lambda: packed([f",{OPENING},100.5,3,buy"]),
    "una sin identificador entre otras": lambda: packed(
        [trade(0), f",{OPENING + 1},100,1,BUY", trade(2)]
    ),
    "un identificador en blanco": lambda: packed([trade(0), f"  ,{OPENING + 1},100,1,buy"]),
    "sin precio": lambda: packed([trade(0), trade(1, price="")]),
    "un precio que no lo es": lambda: packed([trade(0), trade(1, price="x")]),
    "un precio de 0": lambda: packed([trade(0), trade(1, price="0")]),
    "un precio infinito": lambda: packed([trade(0), trade(1, price="inf")]),
    "un precio sin número": lambda: packed([trade(0), trade(1, price="nan")]),
    "un tamaño de 0": lambda: packed([trade(0), trade(1, size="0")]),
    "un tamaño negativo": lambda: packed([trade(0), trade(1, size="-3")]),
    "sin lado": lambda: packed([trade(0), trade(1, side="")]),
    "otro lado": lambda: packed([trade(0), trade(1, side="buyer")]),
}


@pytest.mark.parametrize("case", UNREADABLE)
def test_a_row_that_does_not_read_leaves_the_day_without_a_map(case: str) -> None:
    body = UNREADABLE[case]()
    with pytest.raises(ValueError):
        minutos(body, DAY)
    kucoin = KuCoin()
    kucoin.put("SOLUSDTM", DAY, body)
    found = un_dia("SOLUSDTM", DAY, kucoin)
    assert (found["causa"], found["mapa"], found["operaciones"]) == ("fila_ilegible", None, None)
    assert (found["md5"], found["bytes"]) == (digest(body), len(body))


def test_what_the_summary_says_of_each_file() -> None:
    body = packed([trade(60_000), trade(60_001), trade(180_000)])
    right = {
        "url": f"{cinta.BASE}/BTCUSDTM/BTCUSDTM-trades-2025-04-15.zip",
        "bytes": len(body),
        "md5_publicado": digest(body),
        "md5": digest(body),
        "operaciones": 3,
        "mapa": cinta.mapa([1, 3]),
        "causa": None,
    }
    nothing = {"operaciones": None, "mapa": None}
    other = "0" * 32
    alien = packed([trade(0), trade(-1)])
    said = {"md5_publicado": digest(alien), "md5": digest(alien), "bytes": len(alien)}
    cases: list[tuple[bytes | None, str | None, dict[str, Any]]] = [
        (body, "", {}),
        (body, digest(body).upper(), {}),  # the name is not needed, nor the case
        (body, other, nothing | {"md5_publicado": other, "causa": "suma_distinta"}),
        (body, None, nothing | {"md5_publicado": None, "causa": "sin_suma"}),
        (body, "<html>", nothing | {"md5_publicado": None, "causa": "sin_suma"}),
        (body, " \n", nothing | {"md5_publicado": None, "causa": "sin_suma"}),
        (alien, "", nothing | said | {"causa": "de_otro_dia"}),
        (
            None,
            None,
            nothing | {"md5_publicado": None, "md5": None, "bytes": None, "causa": "sin_archivo"},
        ),
    ]
    for content, sum_, change in cases:
        kucoin = KuCoin()
        if content is not None:
            kucoin.put("XBTUSDTM", DAY, content, sum_)
        assert un_dia("XBTUSDTM", DAY, kucoin) == right | change, change


# the days of each contract ----------------------------------------------------------------------


def test_the_days_with_some_eligible_minute() -> None:
    whole = dias_de(None)
    assert (len(whole), whole[0], whole[-1]) == (439, date(2024, 11, 19), date(2026, 1, 31))
    assert dias_de(datetime(2020, 1, 1, tzinfo=UTC)) == whole
    minute = timedelta(minutes=1)
    midnight = datetime(2025, 4, 15, tzinfo=UTC)
    for opened, first in (
        (midnight, date(2025, 4, 15)),
        (midnight + timedelta(hours=9), date(2025, 4, 15)),
        (midnight - minute, date(2025, 4, 14)),  # with one minute, the day is asked for
        (midnight - minute + timedelta(seconds=1), date(2025, 4, 15)),
    ):
        assert dias_de(opened) == [day for day in whole if day >= first], opened
    assert dias_de(WINDOW.fin) == []


# the whole download ----------------------------------------------------------------------


DAYS = [DAY, DAY + timedelta(days=1)]
CONTRACTS: dict[str, datetime | None] = {"SOLUSDTM": None, "XBTUSDTM": None}


def world() -> KuCoin:
    """Of four files, three: one is missing, another one has another sum."""
    kucoin = KuCoin()
    kucoin.put("SOLUSDTM", DAYS[0], packed([trade(0)]))
    kucoin.put("XBTUSDTM", DAYS[0], packed([trade(60_000)]), "0" * 32)
    kucoin.put("XBTUSDTM", DAYS[1], packed([trade(86_400_000)]))
    return kucoin


def run(kucoin: Callable[[str], bytes | None], out: Path, **changes: Any) -> Path:
    given: dict[str, Any] = {
        "aperturas": CONTRACTS,
        "commit": COMMIT,
        "now": lambda: "2026-12-24T10:00:00+00:00",
        "dias": lambda opened: DAYS,
    } | changes
    try:
        return descargar(
            given["aperturas"], given["commit"], out, kucoin, given["now"], given["dias"]
        )
    except cinta.CintaNoValida as error:  # it reads back what it writes, and it is always good
        raise AssertionError(f"a summary that does not read: {error}") from error


def test_the_download_is_one_file_that_reads_whole(tmp_path: Path) -> None:
    kucoin, out = world(), tmp_path / "sub" / "cinta.json"
    assert run(kucoin, out) == out
    found = cinta.leer(out)
    assert {c: {d: day.causa for d, day in days.items()} for c, days in found.dias.items()} == {
        "SOLUSDTM": {DAYS[0]: None, DAYS[1]: "sin_archivo"},
        "XBTUSDTM": {DAYS[0]: "suma_distinta", DAYS[1]: None},
    }
    marks = found.dias["SOLUSDTM"][DAYS[0]].marcas
    assert marks is not None and marks[0] and sum(marks) == 1
    assert found.cabecera == {
        "formato": cinta.FORMATO,
        "ventana": {"inicio": "2024-11-19T00:00:00+00:00", "fin": "2026-02-01T00:00:00+00:00"},
        "contratos": ["SOLUSDTM", "XBTUSDTM"],
        "descarga": "2026-12-24T10:00:00+00:00",
        "commit": COMMIT,
    }
    assert [path.name for path in out.parent.iterdir()] == ["cinta.json"]
    # each file once, and nothing else
    zips = {cinta.direccion(c, day) for c in CONTRACTS for day in DAYS}
    assert {url.removesuffix(".CHECKSUM") for url in kucoin.asked} == zips
    assert set(kucoin.asked.values()) == {1}
    # it is written once
    with pytest.raises(FileExistsError):
        run(kucoin, out)
    assert set(kucoin.asked.values()) == {1}


def test_every_outcome_of_a_file_is_written_and_read(tmp_path: Path) -> None:
    """The size and the sums that it leaves are those the reader asks for (F4E4-28)."""
    good, alien = packed([trade(0)]), packed([trade(-1)])
    files: list[tuple[bytes | None, str | None, str | None]] = [
        (good, "", None),
        (packed([]), "", None),  # a day without a single trade
        (None, None, "sin_archivo"),
        (good, None, "sin_suma"),
        (b"", None, "sin_suma"),
        (good, "0" * 32, "suma_distinta"),
        (b"", "0" * 32, "suma_distinta"),
        (packed([f",{OPENING},100.5,3,buy"]), "", "fila_ilegible"),
        (b"", "", "fila_ilegible"),
        (alien, "", "de_otro_dia"),
    ]
    days = [DAY + timedelta(days=n) for n in range(len(files))]
    kucoin = KuCoin()
    for day, (body, sum_, _) in zip(days, files, strict=True):
        moved = body
        if body in (good, alien) and body is not None:  # its trade, in the day of its file
            shift = (day - DAY).days * 86_400_000
            moved = packed([trade(shift if body == good else shift - 1)])
        if moved is not None:
            kucoin.put("SOLUSDTM", day, moved, sum_)
    out = run(kucoin, tmp_path / "cinta.json", aperturas={"SOLUSDTM": None}, dias=lambda _: days)
    found = cinta.leer(out).dias["SOLUSDTM"]
    assert [found[day].causa for day in days] == [causa for _, _, causa in files]


def test_the_same_files_give_the_same_bytes(tmp_path: Path) -> None:
    first, again = (run(world(), tmp_path / f"{n}.json") for n in range(2))
    assert first.read_bytes() == again.read_bytes()


def test_it_goes_on_where_it_stopped(tmp_path: Path) -> None:
    out, notes = tmp_path / "cinta.json", tmp_path / "cinta.parcial.jsonl"
    kucoin = world()
    broken = cinta.direccion("XBTUSDTM", DAYS[1])

    def without(url: str) -> bytes | None:
        if url != broken:
            return kucoin(url)
        until = time.monotonic() + 10  # the last one to fail: the other three are noted by then
        while time.monotonic() < until and len(notes.read_text("utf-8").splitlines()) < 4:
            time.sleep(0.01)
        raise SinRed(url)

    with pytest.raises(SinRed):  # that KuCoin does not answer is not that there is no file
        run(without, out)
    assert not out.exists()
    noted = [tuple(json.loads(line)[:2]) for line in notes.read_text("utf-8").splitlines()[1:]]
    others = [(contract, day.isoformat()) for contract in CONTRACTS for day in DAYS]
    others.remove(("XBTUSDTM", DAYS[1].isoformat()))
    assert sorted(noted) == sorted(others)
    before = kucoin.asked.copy()
    run(kucoin, out)
    for contract, day in noted:  # what was noted is not asked for again
        url = cinta.direccion(contract, date.fromisoformat(day))
        assert kucoin.asked[url] == before[url] == 1
    assert out.read_bytes() == run(world(), tmp_path / "whole.json").read_bytes()
    assert not notes.exists()


def test_a_note_cut_in_the_middle_is_asked_for_again(tmp_path: Path) -> None:
    out, notes = tmp_path / "cinta.json", tmp_path / "cinta.parcial.jsonl"
    head = {"formato": cinta.FORMATO, "commit": COMMIT, "contratos": sorted(CONTRACTS)}
    kucoin = world()
    good = [["SOLUSDTM", DAYS[0].isoformat(), un_dia("SOLUSDTM", DAYS[0], kucoin)],
            ["SOLUSDTM", DAYS[1].isoformat(), un_dia("SOLUSDTM", DAYS[1], kucoin)]]  # fmt: skip
    lines = [json.dumps(line) + "\n" for line in (head, *good)]
    notes.write_text("".join(lines)[:-20], encoding="utf-8", newline="\n")
    kucoin.asked.clear()
    run(kucoin, out)
    assert kucoin.asked[cinta.direccion("SOLUSDTM", DAYS[0])] == 0
    assert kucoin.asked[cinta.direccion("SOLUSDTM", DAYS[1])] == 1
    assert out.read_bytes() == run(world(), tmp_path / "whole.json").read_bytes()


def test_the_notes_of_another_code_or_of_other_contracts_are_not_used(tmp_path: Path) -> None:
    kucoin = world()

    def nobody(url: str) -> bytes | None:
        raise SinRed(url)

    for n, change in enumerate(({"commit": "d" * 40}, {"aperturas": {"SOLUSDTM": None}})):
        out = tmp_path / f"{n}.json"
        with pytest.raises(SinRed):
            run(nobody, out)
        with pytest.raises(FileExistsError, match="otro código o contratos"):
            run(kucoin, out, **change)
    assert not kucoin.asked


@pytest.mark.parametrize(
    "day", [date(2024, 11, 18), date(2026, 2, 1), date(2026, 11, 20), date(2023, 1, 1)]
)
def test_a_day_outside_the_development_is_refused(tmp_path: Path, day: date) -> None:
    kucoin = KuCoin()
    with pytest.raises(ValueError, match="no es un día entero del desarrollo"):
        run(kucoin, tmp_path / "cinta.json", dias=lambda opened: [DAY, day])
    assert not kucoin.asked and not list(tmp_path.iterdir())


# the network ----------------------------------------------------------------------


class Answer(io.BytesIO):
    """What ``urlopen`` gives: a body that is closed after reading it."""


def test_only_a_404_says_that_there_is_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(descargar_cinta.time, "sleep", waited.append)
    script: list[bytes | Exception] = []
    headers: list[dict[str, str]] = []

    def answer(request: urllib.request.Request, timeout: float) -> Answer:
        headers.append(dict(request.header_items()))
        said = script.pop(0)
        if isinstance(said, Exception):
            raise said
        return Answer(said)

    monkeypatch.setattr(urllib.request, "urlopen", answer)

    def status(code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError("https://x", code, "x", Message(), None)

    script[:] = [b"body"]
    assert bajar("https://x") == b"body" and not waited
    script[:] = [status(404)]
    assert bajar("https://x") is None and not waited
    for error in (status(500), status(403), status(429), urllib.error.URLError("x"),
                  TimeoutError(), ConnectionResetError()):  # fmt: skip
        script[:] = [error, b"later"]
        waited.clear()
        assert bajar("https://x") == b"later" and waited == [2], error
        script[:] = [error] * 6
        waited.clear()
        with pytest.raises(SinRed):
            bajar("https://x")
        assert waited == [2, 4, 8, 16, 32] and not script, error
    # it says nothing of who asks
    assert {tuple(sorted(given.items())) for given in headers} == {(("User-agent", "Mozilla/5.0"),)}
