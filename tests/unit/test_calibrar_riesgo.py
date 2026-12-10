"""The calibration tool from end to end (02 §6.11.2 and §6.11.10, F4-A9): the spy reader over
the six zones, also in the F3 engine of T_max, the stop without writing anything, and the
repetition without network and without the clock. No file of a reserved day of the history is
ever opened, not even for its SHA-256 (F4E4-15)."""

from __future__ import annotations

import builtins
import csv
import gzip
import hashlib
import io
import json
import re
import shutil
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kbot.backtest.partitions import TEST_START, VALIDATION_START
from kbot.backtest.reader import Read, read_minutes
from kbot.history import store
from kbot.history.timeframes import historical_minute
from kbot.market.last_candles import Ohlcv
from kbot.risk.params import RiskParameters
from tests.unit.backtest.history import write_days
from tests.unit.test_calibracion_comisiones import PAGE, _body, _capture
from tools import calibrar_riesgo
from tools.calibracion import grabador
from tools.calibracion.lector import VENTANAS, FueraDeVentana, Lector

REPO = Path(__file__).resolve().parents[2]
WINDOW = VENTANAS["grabador"]
DEVELOPMENT = VENTANAS["desarrollo"]
M = timedelta(minutes=1)
NEW = "NEWUSDTM"  # a Futures contract opened after the development: only the recorder
OLD = "OLD-USDT"  # a Spot pair with two days of development: outside the set
ENGINE = "ETHUSDTM"  # of the F3 universe: only the engine of T_max reads it
OPENED = datetime(2026, 11, 1, tzinfo=UTC)
ZONES = {  # days of the history in the development, the validation and the test
    OLD: (date(2025, 1, 1), date(2025, 1, 2), date(2026, 3, 1), date(2026, 7, 1)),
    ENGINE: (date(2025, 4, 1), date(2026, 3, 2), date(2026, 7, 2)),
}


def _pg(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S+00")


def _gz(path: Path, header: str, rows: list[list[str]]) -> None:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header.split(","))
    writer.writerows(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(out.getvalue().encode("utf-8"), mtime=0))


def _hashes(folder: Path) -> None:
    lines = [
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(folder).as_posix()}\n"
        for p in sorted(folder.rglob("*.csv.gz"))
    ]
    (folder / "huellas.txt").write_text("".join(lines), encoding="utf-8", newline="\n")


def _price(i: int) -> Decimal:
    return Decimal(100) + Decimal(i % 37) / 10 + Decimal(i % 11) / 20


def _extraction(folder: Path) -> None:
    last, mark, books = [], [], []
    for i in range(grabador.MINUTES):
        t = WINDOW.inicio + i * M
        p = _price(i)
        high = p + Decimal("0.2") + Decimal(i % 5) * Decimal("0.03")
        low = p - Decimal("0.2") - Decimal(i % 7) * Decimal("0.02")
        for symbol, market in ((NEW, "FUTURES"), (OLD, "SPOT")):
            last.append(
                [market, symbol, _pg(t), str(p), str(high), str(low), str(p), "cerrada_rest"]
            )
        mark.append(["FUTURES", NEW, _pg(t), str(p + Decimal(i % 13 - 6) / 1000), "cerrada_rest"])
        size = str(3000 + (i % 17) * 200)
        bids = [[str(p - Decimal("0.05") * (j + 1)), size] for j in range(5)]
        asks = [[str(p + Decimal("0.05") * (j + 1)), size] for j in range(5)]
        slot, published = _pg(t + timedelta(seconds=50)), _pg(t + timedelta(seconds=49))
        sides = (json.dumps(bids), json.dumps(asks))
        books.append(["FUTURES", NEW, "5", _pg(t), slot, str(i), published, *sides])
        if i < 10:  # the 50-level channel, not full: never read
            books.append(["FUTURES", NEW, "50", _pg(t), _pg(t), str(i), _pg(t), "[]", "[]"])
    _gz(
        folder / "velas_last" / "todo.csv.gz",
        "market,symbol,open_time,open,high,low,close,state",
        last,
    )
    _gz(folder / "velas_mark" / "todo.csv.gz", "market,symbol,open_time,close,state", mark)
    _gz(
        folder / "libros" / "todo.csv.gz",
        "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks",
        books,
    )
    _gz(
        folder / "canales" / "todo.csv.gz",
        "market,symbol,depth,intervalos",
        [["FUTURES", NEW, "5", str(grabador.SLOTS)], ["FUTURES", NEW, "50", "60"]],
    )
    evaluated = _pg(datetime(2026, 12, 19, 23, 59, 30, tzinfo=UTC))
    _gz(
        folder / "universo.csv.gz",
        "evaluated_at,market,symbol,rank,in_universe,l50_candidate",
        [
            [evaluated, "FUTURES", NEW, "1", "t", "f"],
            [evaluated, "FUTURES", "GONEUSDTM", "2", "f", "f"],
            [evaluated, "SPOT", OLD, "1", "t", "f"],
        ],
    )
    opened = str(int(OPENED.timestamp() * 1000))
    _gz(
        folder / "metadatos.csv.gz",
        "market,symbol,observed_at,tick_size,quantity_step,multiplier,first_open_date",
        [
            ["FUTURES", NEW, "2026-11-19 21:00:00+00", "0.01", "1", "0.01", opened],
            ["FUTURES", NEW, "2026-12-20 00:20:00+00", "0.01", "1", "0.01", opened],
            ["SPOT", OLD, "2026-11-19 21:00:00+00", "0.0001", "0.0001", "1", ""],
        ],
    )
    _hashes(folder)


def _history(root: Path) -> dict[str, set[datetime]]:
    """Whole days of OLD and ENGINE in the development, the validation and the test; the
    development minutes of each, which are the only ones the tool may read."""
    days: dict[tuple[str, str, date], list[Ohlcv]] = {}
    allowed: dict[str, set[datetime]] = {}
    for symbol, zone_days in ZONES.items():
        market = "SPOT" if symbol == OLD else "FUTURES"
        for day in zone_days:
            start = datetime.combine(day, time(), UTC)
            candles = []
            for i in range(1440):
                p = _price(i)
                candles.append(Ohlcv(start + i * M, p, p + 1, p - 1, p, Decimal(1), Decimal(100)))
            days[(market, symbol, day)] = candles
            if DEVELOPMENT.contiene(start):
                allowed.setdefault(symbol, set()).update(c.open_time for c in candles)
    write_days(root, days)
    return allowed


@dataclass
class Mundo:
    extraccion: Path
    captura: Path
    historico: Path
    allowed: dict[str, set[datetime]]

    def entradas(self, **changes: Any) -> calibrar_riesgo.Entradas:
        values: dict[str, Any] = {
            "version": "v1",
            "extraccion": self.extraccion,
            "captura": self.captura,
            "historico": self.historico,
            "repositorio": REPO,
            "commit": "a" * 40,
            "codigo": "c" * 64,
            "commit_extraccion": "b" * 40,
        }
        values.update(changes)
        return calibrar_riesgo.Entradas(**values)


def _capture_folder(tmp: Path, page: str = PAGE) -> Path:
    return _capture(
        tmp,
        {
            "tabla_vip.html": page.encode(),
            "todos_los_tickers.json": _body("spot_all_tickers.json"),
            "contratos_futures.json": _body("classic_contracts_active.json"),
            "instrumento_spot_BTC-USDT.json": _body("v2_instrument_spot.json"),
        },
    )


@pytest.fixture(scope="module")
def mundo(tmp_path_factory: pytest.TempPathFactory) -> Mundo:
    base = tmp_path_factory.mktemp("calibracion")
    _extraction(base / "extraccion")
    allowed = _history(base / "historico")
    return Mundo(base / "extraccion", _capture_folder(base), base / "historico", allowed)


# The files of the days of the validation and of the test in the history: never opened.
RESERVED = frozenset(
    f"{day.isoformat()}{suffix}"
    for days in ZONES.values()
    for day in days
    if not DEVELOPMENT.contiene(datetime.combine(day, time(), UTC))
    for suffix in (".parquet", ".json")
)


@contextmanager
def no_reserved_file(patch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Fails on any attempt to name or open a file of a reserved day: through the store of
    the history (the Parquet files are opened by pyarrow, from a path of ``store.paths``) and
    through Python's own reading, also for a SHA-256."""
    attempts: list[str] = []

    def guard(target: object) -> None:
        name = Path(str(target)).name
        if name in RESERVED:
            attempts.append(name)
            raise AssertionError(f"a file of a reserved day: {target}")

    original_paths = store.paths

    def paths(root: Path, market: str, symbol: str, day: date) -> tuple[Path, Path]:
        found = original_paths(root, market, symbol, day)
        for target in found:
            guard(target)
        return found

    patch.setattr(store, "paths", paths)
    for method in ("open", "read_bytes", "read_text"):
        original = getattr(Path, method)

        def spy(self: Path, *args: object, _original: Any = original, **kwargs: object) -> Any:
            guard(self)
            return _original(self, *args, **kwargs)

        patch.setattr(Path, method, spy)
    real_open = builtins.open

    def opening(file: Any, *args: Any, **kwargs: Any) -> Any:
        guard(file)
        return real_open(file, *args, **kwargs)

    patch.setattr(builtins, "open", opening)
    yield attempts


class _Espia(Lector):
    seen: list[tuple[str, str, datetime]]

    def leer(self, fuente: str, instrumento: str, minuto: datetime) -> datetime:
        type(self).seen.append((fuente, instrumento, minuto))
        return super().leer(fuente, instrumento, minuto)


@dataclass
class Primera:
    out: calibrar_riesgo.Salida
    seen: list[tuple[str, str, datetime]]


@pytest.fixture(scope="module")
def primera(mundo: Mundo) -> Iterator[Primera]:
    _Espia.seen = []
    with pytest.MonkeyPatch.context() as patch, no_reserved_file(patch) as attempts:
        patch.setattr(calibrar_riesgo, "Lector", _Espia)
        out = calibrar_riesgo.calibrate(mundo.entradas())
    assert attempts == []
    yield Primera(out, list(_Espia.seen))


def test_the_tool_reads_exactly_the_authorised_minutes(mundo: Mundo, primera: Primera) -> None:
    seen = primera.seen
    for fuente, _symbol, minute in seen:
        assert VENTANAS[fuente].contiene(minute)
    window = {WINDOW.inicio + i * M for i in range(grabador.MINUTES)}

    def read(fuente: str, symbol: str) -> set[datetime]:
        return {m for f, s, m in seen if (f, s) == (fuente, symbol)}

    assert read("grabador", NEW) == window
    assert read("grabador", OLD) == window
    # the development of the set, and the one the F3 engine reads for T_max: the days of
    # the validation and of the test are in the history and never reach the reader
    assert read("desarrollo", OLD) == mundo.allowed[OLD]
    assert read("desarrollo", ENGINE) == mundo.allowed[ENGINE]
    assert {s for f, s, _ in seen if f == "desarrollo"} == {OLD, ENGINE}
    counts = primera.out.registro["lector"]
    assert counts["desarrollo"][ENGINE]["primero"] == "2025-04-01T00:00:00+00:00"  # type: ignore[index]
    assert set(counts) == {"grabador", "desarrollo"}  # type: ignore[arg-type]


def test_only_the_instrument_with_every_coverage_is_in_the_set(primera: Primera) -> None:
    out = primera.out
    assert out.conjunto is not None
    assert out.params is not None
    params = RiskParameters.model_validate_json(out.conjunto)
    assert params.fingerprint() == out.huella
    for name in ("g_1m", "s_min", "kappa", "k_atr", "b_d"):
        assert set(getattr(params, name)) == {NEW}, name
    assert [p.tau_seconds for p in params.g_tau] == [60, 120, 300, 900, 3600, 14400]
    assert params.g_val == params.g_tau[0].g
    assert params.g_cont == params.g_tau[3].g
    assert (params.m_safe, params.tau_fresh_seconds, params.tau_exec_seconds) == (
        Decimal("0.01"),
        10,
        12,
    )
    assert params.spot_fee_table.pairs == {}
    assert params.spot_fee_table.class_rates["B"] == Decimal("0.002")
    rows = {r["simbolo"]: r for r in out.cifras["instrumentos"]}  # type: ignore[attr-defined]
    assert rows[NEW]["dentro"] and not rows[NEW]["desarrollo_aplicable"]
    assert rows[NEW]["canal"] == 5
    assert rows[NEW]["libros"] == {"muestras": grabador.MINUTES, "censurados": 0}
    assert not rows[OLD]["dentro"]
    assert any(w.startswith("g desarrollo") for w in rows[OLD]["por_que_fuera"])
    assert any(w.startswith("s_min grabador") for w in rows[OLD]["por_que_fuera"])
    # T_max: the three families, each under its version for the risk (the identity of the
    # code and the hash, F4E4-17), run by the engine of the commit, from its F3 report
    families = out.registro["t_max"]["familias"]  # type: ignore[index]
    assert set(families) == {"tendencia", "breakout", "reversion_media"}
    for family, record in families.items():
        assert record["version"] == "c" * 64 + "+" + record["hash_parametros"]
        assert record["version_motor"] == "a" * 40 + "+" + record["hash_parametros"]
        assert record["informe"]["archivo"].startswith(f"docs/informes/exploratorio/{family}_")
        assert (record["segundos"] is None) == (record["razon"] is not None)
        if record["segundos"] is None:
            assert family not in params.t_max_seconds


def test_the_same_inputs_give_the_same_bytes_without_network(
    mundo: Mundo, primera: Primera, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("the calibration opened a connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    # every file of a reserved day changed (F4E4-15): it is never opened, so nothing changes
    history = tmp_path / "historico"
    shutil.copytree(mundo.historico, history)
    changed = [p for p in history.rglob("*") if p.name in RESERVED]
    assert len(changed) == 2 * 4  # the .parquet and the .json of four reserved days
    for target in changed:
        target.write_bytes(b"otro contenido")
    out_root = tmp_path / "salida"
    with no_reserved_file(monkeypatch) as attempts:
        again, written = calibrar_riesgo.run(mundo.entradas(historico=history), out_root)
    assert attempts == []
    tmp_path = out_root
    assert again.conjunto == primera.out.conjunto
    assert again.huella == primera.out.huella
    assert calibrar_riesgo._json(again.registro) == calibrar_riesgo._json(primera.out.registro)
    assert calibrar_riesgo._json(again.cifras) == calibrar_riesgo._json(primera.out.cifras)
    assert [p.relative_to(tmp_path).as_posix() for p in written] == [
        "config/riesgo/parametros_v1.json",
        "docs/informes/calibracion/registro_v1.json",
        "docs/informes/calibracion/cifras_v1.json",
    ]
    assert written[0].read_bytes() == primera.out.conjunto
    with pytest.raises(calibrar_riesgo.EntradaNoValida):
        calibrar_riesgo.write(again, tmp_path)  # a version is written once


def test_the_tool_never_reads_the_clock() -> None:
    files = [REPO / "tools" / "calibrar_riesgo.py"] + [
        p
        for p in sorted((REPO / "tools" / "calibracion").glob("*.py"))
        if p.name != "capturar_comisiones.py"  # the capture keeps its reception time
    ]
    clock = re.compile(r"\bnow\(|utcnow|\btoday\(|time\.time|perf_counter\(|monotonic\(")
    for path in files:
        assert not clock.search(path.read_text(encoding="utf-8")), path.name


def test_another_capture_changes_the_recorded_input(tmp_path: Path, mundo: Mundo) -> None:
    other = _capture_folder(tmp_path, PAGE.replace("<h2>", "<h2> "))
    first = calibrar_riesgo.capture_record(mundo.captura)
    second = calibrar_riesgo.capture_record(other)
    assert first["indice"] != second["indice"]
    assert first["archivos"]["tabla_vip.html"] != second["archivos"]["tabla_vip.html"]  # type: ignore[index]


BEFORE = datetime(2026, 11, 19, 22, 9, tzinfo=UTC)  # recorded from 17 to 19 Nov: the test
C = datetime(2026, 12, 20, tzinfo=UTC)


@pytest.mark.parametrize(
    ("kind", "symbol", "depth", "minute"),
    [
        ("velas_last", NEW, None, BEFORE),
        ("velas_last", NEW, None, C),
        # F4E4-16: a book is checked before its channel is chosen: of the chosen channel, of
        # the discarded one and of an instrument outside the universe, at C and before
        ("libros", NEW, "5", C),
        ("libros", NEW, "50", C),
        ("libros", NEW, "50", BEFORE),
        ("libros", "GONEUSDTM", "5", C),
    ],
)
def test_a_recorder_minute_outside_its_window_stops_without_writing(
    mundo: Mundo, tmp_path: Path, kind: str, symbol: str, depth: str | None, minute: datetime
) -> None:
    folder = tmp_path / "extraccion"
    shutil.copytree(mundo.extraccion, folder)
    if kind == "velas_last":
        _gz(
            folder / "velas_last" / "extra.csv.gz",
            "market,symbol,open_time,open,high,low,close,state",
            [["FUTURES", symbol, _pg(minute), "1", "1", "1", "1", "cerrada_rest"]],
        )
    else:
        slot = _pg(minute + timedelta(seconds=50))
        _gz(
            folder / "libros" / "extra.csv.gz",
            "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks",
            [["FUTURES", symbol, depth, _pg(minute), slot, "1", slot, "[]", "[]"]],
        )
    _hashes(folder)
    root = tmp_path / "salida"
    with pytest.raises(FueraDeVentana):
        calibrar_riesgo.run(mundo.entradas(extraccion=folder), root)
    assert not root.exists()


@pytest.mark.parametrize(
    ("symbol", "minute"),
    [
        (OLD, VALIDATION_START),  # the series of the set
        (ENGINE, TEST_START + timedelta(days=5)),  # inside the engine of T_max
    ],
)
def test_a_history_minute_outside_the_development_stops_without_writing(
    mundo: Mundo, tmp_path: Path, symbol: str, minute: datetime
) -> None:
    def leaking(root: Path, market: str, name: str, start: datetime, end: datetime) -> Read:
        got = read_minutes(root, market, name, start, end)
        if name != symbol:
            return got
        extra = Ohlcv(
            minute, Decimal(1), Decimal(1), Decimal(1), Decimal(1), Decimal(1), Decimal(1)
        )
        return Read(
            [*got.minutes, historical_minute(market, name, extra)], got.invalid_days, got.states
        )

    # without books, so that the stop comes sooner: the books are read before the series
    folder = tmp_path / "extraccion"
    shutil.copytree(mundo.extraccion, folder)
    _gz(
        folder / "libros" / "todo.csv.gz",
        "market,symbol,depth,minute_start,slot_start,sequence,published_at,bids,asks",
        [],
    )
    _hashes(folder)
    root = tmp_path / "salida"
    with pytest.raises(FueraDeVentana, match=f"desarrollo {symbol}"):
        calibrar_riesgo.run(mundo.entradas(extraccion=folder), root, inner=leaking)
    assert not root.exists()


def test_the_history_record_checks_each_day_before_opening_it(
    mundo: Mundo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4E4-15: the record names only the days of the spans asked of the reader, and a span
    that reaches a reserved day stops before any file is opened."""
    named: list[tuple[str, date]] = []
    original = store.paths

    def paths(root: Path, market: str, symbol: str, day: date) -> tuple[Path, Path]:
        named.append((symbol, day))
        return original(root, market, symbol, day)

    monkeypatch.setattr(store, "paths", paths)
    day = datetime(2025, 1, 1, tzinfo=UTC)
    record = calibrar_riesgo.history_files(
        mundo.historico, [("SPOT", OLD, day + timedelta(hours=1), day + timedelta(hours=2))]
    )
    entry = record[f"SPOT {OLD}"]
    assert (entry["dias"], entry["primero"], entry["archivos"]) == (1, "2025-01-01", 2)  # type: ignore[index]
    assert entry["solicitado"] is not None  # type: ignore[index]
    assert named == [(OLD, date(2025, 1, 1))]
    named.clear()
    for start, end in (
        (VALIDATION_START, VALIDATION_START + timedelta(days=1)),
        (VALIDATION_START - timedelta(hours=1), VALIDATION_START + M),  # across the edge
    ):
        with pytest.raises(FueraDeVentana, match="no es del desarrollo"):
            calibrar_riesgo.history_files(mundo.historico, [("SPOT", OLD, start, end)])
        assert named == []


def test_a_bad_extraction_or_version_stops_before_reading(mundo: Mundo, tmp_path: Path) -> None:
    with pytest.raises(calibrar_riesgo.EntradaNoValida):
        calibrar_riesgo.calibrate(mundo.entradas(version="1"))
    with pytest.raises(calibrar_riesgo.EntradaNoValida):
        calibrar_riesgo.calibrate(mundo.entradas(commit_extraccion="abc"))
    with pytest.raises(calibrar_riesgo.EntradaNoValida):
        calibrar_riesgo.calibrate(mundo.entradas(codigo="a" * 40))
    folder = tmp_path / "extraccion"
    shutil.copytree(mundo.extraccion, folder)
    (folder / "huellas.txt").write_text("", encoding="utf-8")
    with pytest.raises(calibrar_riesgo.EntradaNoValida):
        calibrar_riesgo.calibrate(mundo.entradas(extraccion=folder))
