"""The evaluation over Kraken's Futures, over a small synthetic history: two contracts and four
days (02 §12.7.8; KE1, KE4, KE5 and KE6)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kbot.backtest import explora_kraken, informe_kraken
from kbot.backtest.adverso import Reading
from kbot.backtest.explora_kraken import (
    Actividad,
    EntradaNoValida,
    actividad,
    aperturas,
    captura_de,
    comisiones,
    conserva,
    contratos,
    explora,
    lector,
    main,
)
from kbot.backtest.partitions import VALIDATION_START, SealedPartition, segment
from kbot.backtest.position import ExitReason
from kbot.capa.captura import Archivos, CapturaNoValida
from kbot.history.timeframes import MinuteCandle
from kbot.kraken.comisiones_publicas import guarda, recoge
from kbot.kraken.comisiones_publicas import main as captura_main
from kbot.kraken.rest import Respuesta
from kbot.market.last_candles import Ohlcv
from kbot.strategies.version import repository_commit
from tests.unit.backtest.history import DAY, write_history
from tests.unit.strategies.support import DAYS, MINUTES, START, short_fichas, walk_minutes

COMMIT = "c" * 40
MINUTE = timedelta(minutes=1)
WINDOWS = (
    segment("tramo 1", START + DAY, START + 2 * DAY, warmup=DAY),
    segment("tramo 2", START + 2 * DAY, START + 4 * DAY, warmup=DAY),
)
OPENED = {"PFXBTUSD": "2022-03-22T13:15:36Z", "PFSTRKUSD": "2025-01-24T15:24:02Z"}
FEES = Path(__file__).parents[2] / "fixtures/kraken/feeschedules_2026-12-29.json"


def candle(m: MinuteCandle, symbol: str, **changes: Any) -> MinuteCandle:
    c = m.candle
    values = {"low": c.low, "high": c.high, "volume": c.volume, **changes}
    return replace(
        m,
        symbol=symbol,
        candle=Ohlcv(
            c.open_time,
            c.open,
            values["high"],
            values["low"],
            c.close,
            values["volume"],
            c.turnover,
        ),
    )


def writes_contracts(root: Path, opened: dict[str, str], name: str = "instruments_1") -> None:
    folder = root / "contratos"
    folder.mkdir(exist_ok=True)
    items = [{"symbol": f"PF_{s[2:]}", "openingDate": o} for s, o in opened.items()]
    body = json.dumps({"result": "success", "instruments": items}).encode()
    (folder / f"{name}.json").write_bytes(body)
    (folder / f"{name}.sha256").write_text(hashlib.sha256(body).hexdigest() + "\n", "ascii")


@pytest.fixture(scope="module")
def history(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """In STRK three minutes of every ten have no trades: 70 % is not enough."""
    root = tmp_path_factory.mktemp("kraken")
    other = walk_minutes(DAYS * 1440, seed=5, market="FUTURES", symbol="PFSTRKUSD", price=200.0)
    last = [candle(m, "PFXBTUSD") for m in MINUTES]
    last += [
        candle(m, "PFSTRKUSD", **({"volume": Decimal(0)} if i % 10 < 3 else {}))
        for i, m in enumerate(other)
    ]
    far = Decimal("0.5")
    mark = [candle(m, m.symbol, low=m.candle.low - far, high=m.candle.high + far) for m in last]
    write_history(root / "last", last)
    write_history(root / "mark", mark)
    writes_contracts(root, OPENED)
    return root


class Dicho:
    """Kraken's two answers, by their route."""

    def __init__(self, symbols: list[str]) -> None:
        items = [{"symbol": f"PF_{s[2:]}"} for s in symbols]
        self.said = {
            "feeschedules": FEES.read_text("utf-8"),
            "instruments": json.dumps({"result": "success", "instruments": items}),
        }

    async def pide(self, ruta: str) -> Respuesta:
        at = datetime(2026, 12, 30, 20, tzinfo=UTC)
        return Respuesta(ruta, f"https://x/{ruta}", {}, at, self.said[ruta])


def capture(folder: Path, symbols: list[str]) -> Path:
    guarda(folder, asyncio.run(recoge(Dicho(symbols))))  # type: ignore[arg-type]
    return folder


@pytest.fixture(scope="module")
def fees(tmp_path_factory: pytest.TempPathFactory) -> Archivos:
    return captura_de(capture(tmp_path_factory.mktemp("c") / "captura", list(OPENED)))


@pytest.fixture(scope="module")
def done(history: Path, fees: Archivos) -> list[Any]:
    return explora(short_fichas(), COMMIT, history, fees, windows=WINDOWS)


def test_the_report_says_everything(done: list[Any], tmp_path: Path) -> None:
    assert [e.family for e, _, _ in done] == ["tendencia", "breakout", "reversion_media"]
    trades = 0
    for evaluation, data, _ in done:
        path = informe_kraken.escribe(evaluation.name, data, tmp_path, tmp_path / "registro")
        assert path.name == f"kraken_{evaluation.name}.md"
        text = path.read_text("utf-8")
        assert json.loads(path.with_suffix(".json").read_text("utf-8")) == json.loads(
            json.dumps(data)
        )
        for words in (
            "## La lectura", "## Lo que hay que saber", "No es una prueba independiente",
            "Sesgo de supervivencia", "no es una cota de la ejecución", "Sin la financiación real",
            "tres familias a la vez", "sin ninguna confianza atribuida", "## Los contratos",
            "## Resultados de los contratos con mercado", "sin conclusión", evaluation.version,
            "escenario adverso de precios publicados", "financiación supuesta",
        ):  # fmt: skip
            assert words in text, words
        assert "KuCoin publica" not in text and "None" not in text
        both, one = data["todos"]["total"], data["con_mercado"]["total"]
        each = data["por_contrato"]
        count = {s: each[s]["recuentos"]["operaciones"] for s in each}
        assert both["recuentos"]["operaciones"] == sum(count.values())
        assert one == each["PFXBTUSD"], "KE5: only the contract with market"
        assert data["lectura"]["operaciones"] == count["PFXBTUSD"], "KE5"
        assert data["lectura"]["media_base"] == one["resultados"]["neto"]["media"]
        scenario = one["resultados"]["escenario_adverso"]
        assert data["lectura"]["media_escenario"] == pytest.approx(scenario["media"])
        for found in (both, one, *each.values()):
            results = found["resultados"]
            assert results["escenario_adverso"]["suma"] <= results["neto"]["suma"], "KE2"
            assert results["financiacion_supuesta"]["suma"] <= results["neto"]["suma"]
            assert found["minutos_sin_mark"] == 0
        trades += sum(count.values())
    assert trades > 0, "the synthetic history must give some trades"


def test_the_costs_are_those_of_kraken(done: list[Any]) -> None:
    for evaluation, data, _ in done:
        assert {p.fee.taker for p in evaluation.pieces} == {Decimal("0.0005")}
        assert data["costes"]["funding"].startswith("sin la financiación real")
        assert data["costes"]["financiacion_supuesta_por_hora"] == "0.0000125"


def test_the_engine_knows_that_the_candles_inherit(
    history: Path, fees: Archivos, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: dict[str, Any] = {}

    def spy(*args: Any, **kwargs: Any) -> Any:
        given.update(kwargs, partition=args[2])
        return real(*args, **kwargs)

    real = explora_kraken.evaluate
    monkeypatch.setattr(explora_kraken, "evaluate", spy)
    explora(short_fichas()[:1], COMMIT, history, fees, windows=WINDOWS)
    assert given["hereda_apertura"] is True, "KS3"
    assert given["partition"] == "desarrollo", "KE1"


def test_mark_changes_nothing_but_the_scenario(
    history: Path, fees: Archivos, done: list[Any], tmp_path: Path
) -> None:
    """KE4, and a minute without mark is counted and uses last alone."""
    root = tmp_path / "otra"
    shutil.copytree(history, root)
    for path in (root / "mark/FUTURES/PFXBTUSD").glob("2026-*"):
        path.unlink()
    again = explora(short_fichas(), COMMIT, root, fees, windows=WINDOWS)
    missing = 0
    for (first, one, _), (second, two, _) in zip(done, again, strict=True):
        assert first.pieces == second.pieces, "KE4"
        a, b = one["por_contrato"]["PFXBTUSD"], two["por_contrato"]["PFXBTUSD"]
        assert a["resultados"]["neto"] == b["resultados"]["neto"], "KE4"
        at_market = b["recuentos"]["operaciones"] * 2 - b["salidas"][ExitReason.TARGET.value]
        assert b["minutos_sin_mark"] == at_market
        assert one["por_contrato"]["PFSTRKUSD"] == two["por_contrato"]["PFSTRKUSD"]
        missing += at_market
    assert missing > 0


def test_the_same_input_gives_the_same_report(
    history: Path, fees: Archivos, done: list[Any]
) -> None:
    again = explora(short_fichas(), COMMIT, history, fees, windows=WINDOWS)
    for (_, one, _), (_, two, _) in zip(done, again, strict=True):
        assert json.dumps(one) == json.dumps(two), "KE6"
        assert informe_kraken.texto(one) == informe_kraken.texto(two), "KE6"


def test_nothing_past_the_development_is_read(history: Path) -> None:
    read = lector({"PFXBTUSD": START})
    with pytest.raises(SealedPartition):
        read(history / "last", "FUTURES", "PFXBTUSD", START, VALIDATION_START + MINUTE)
    found = read(history / "last", "FUTURES", "PFXBTUSD", START, VALIDATION_START)
    assert len(found.minutes) == DAYS * 1440
    late = lector({"PFXBTUSD": START + timedelta(hours=1, seconds=1)})
    found = late(history / "last", "FUTURES", "PFXBTUSD", START, START + DAY)
    assert found.minutes[0].candle.open_time == START + timedelta(minutes=61)
    with pytest.raises(SystemExit):
        main(["--familia", "todas", "--particion", "validacion", "--carpeta", str(history)])


def test_the_activity_counts_the_eligible_minutes(history: Path) -> None:
    before = START - DAY
    whole = actividad(history, "PFSTRKUSD", before, WINDOWS)
    assert whole == Actividad(3 * 1440, 3 * 1440 * 7 // 10) and not whole.con_mercado
    assert actividad(history, "PFXBTUSD", before, WINDOWS).con_mercado
    # It opens within the first window, half a minute into one of them: from the next one.
    opened = START + DAY + timedelta(hours=10, seconds=30)
    late = actividad(history, "PFSTRKUSD", opened, WINDOWS)
    assert late.elegibles == 3 * 1440 - 601
    # And a day without its file is of minutes without trades, not a day less.
    far = (segment("lejos", START + 3 * DAY, START + 5 * DAY, warmup=DAY),)
    assert actividad(history, "PFXBTUSD", before, far) == Actividad(2880, 1440)
    assert actividad(history, "PFXBTUSD", START + 9 * DAY, WINDOWS) == Actividad(0, 0)


def test_the_openings_are_those_kept_with_the_history(tmp_path: Path) -> None:
    with pytest.raises(EntradaNoValida, match="no tiene la respuesta"):
        aperturas(tmp_path)
    writes_contracts(tmp_path, OPENED)
    writes_contracts(tmp_path, OPENED, "instruments_2")
    opened, hashes = aperturas(tmp_path)
    assert opened["PFSTRKUSD"] == datetime(2025, 1, 24, 15, 24, 2, tzinfo=UTC)
    assert len(hashes) == 2
    writes_contracts(tmp_path, {"PFXBTUSD": "2022-03-22T13:15:37Z"}, "instruments_2")
    with pytest.raises(EntradaNoValida, match="en conflicto"):
        aperturas(tmp_path)
    writes_contracts(tmp_path, {"PFXBTUSD": "2022-03-22T13:15:36"}, "instruments_2")
    with pytest.raises(EntradaNoValida, match="sin su zona"):
        aperturas(tmp_path)
    (tmp_path / "contratos/instruments_2.json").write_text('{"instruments": []}')
    with pytest.raises(EntradaNoValida, match="no es la respuesta"):
        aperturas(tmp_path)


def test_the_two_series_have_the_same_contracts(history: Path, tmp_path: Path) -> None:
    assert contratos(history) == ["PFSTRKUSD", "PFXBTUSD"]
    for name in ("last/FUTURES/PFXBTUSD", "mark/FUTURES/PFETHUSD"):
        (tmp_path / name).mkdir(parents=True)
    with pytest.raises(EntradaNoValida, match="los mismos contratos"):
        contratos(tmp_path)


def test_a_history_without_the_opening_of_a_contract_stops(
    history: Path, fees: Archivos, tmp_path: Path
) -> None:
    root = tmp_path / "otra"
    shutil.copytree(history, root)
    writes_contracts(root, {"PFXBTUSD": OPENED["PFXBTUSD"]})
    with pytest.raises(EntradaNoValida, match="cuándo abrieron"):
        explora(short_fichas(), COMMIT, root, fees, windows=WINDOWS)


def test_the_capture_has_the_fee_of_every_contract(tmp_path: Path) -> None:
    folder = capture(tmp_path / "una", ["PFXBTUSD"])
    files = captura_de(folder)
    (fee,) = comisiones(files, ["PFXBTUSD"]).values()
    assert (fee.taker, fee.origin[:21]) == (Decimal("0.0005"), "https://x/feeschedule")
    with pytest.raises(EntradaNoValida, match="PFETHUSD"):
        comisiones(files, ["PFETHUSD", "PFXBTUSD"])
    with pytest.raises(FileExistsError):
        capture(folder, ["PFXBTUSD"])  # never over another one
    with pytest.raises(SystemExit):
        captura_main([str(folder)])
    (folder / "tablas_kraken.json").write_text("{}")
    with pytest.raises(CapturaNoValida, match="no es el archivo capturado"):
        captura_de(folder)
    with pytest.raises(CapturaNoValida):
        capture(tmp_path / "vacia", [])
    assert not (tmp_path / "vacia").exists()


def test_the_whole_capture_is_kept_and_is_the_one_it_says(tmp_path: Path) -> None:
    """F5K3-03: with what is not of the capture left out."""
    folder = capture(tmp_path / "una", ["PFXBTUSD"])
    (folder / "notas.txt").write_text("no es suyo")
    files = captura_de(folder)
    kept = conserva(files, tmp_path / "capturas")
    names = {"captura.json", "contratos_kraken.json", "tablas_kraken.json"}
    assert {p.name for p in kept.iterdir()} == names
    assert conserva(files, tmp_path / "capturas") == kept, "once for all the families"
    for name in names - {"captura.json"}:
        whole = (kept / name).read_bytes()
        (kept / name).write_bytes(whole + b" ")
        with pytest.raises(CapturaNoValida, match="no es el archivo capturado"):
            captura_de(kept)
        with pytest.raises(CapturaNoValida):
            conserva(files, tmp_path / "capturas")
        (kept / name).write_bytes(whole)
    other = captura_de(capture(tmp_path / "dos", ["PFXBTUSD", "PFETHUSD"]))
    for name, body in other.items():
        (kept / name).write_bytes(body)
    with pytest.raises(EntradaNoValida, match="no es la captura"):
        conserva(files, tmp_path / "capturas")


def test_from_the_command_line(
    history: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, out = tmp_path / "historia", tmp_path / "salida"
    shutil.copytree(history, root)
    fees = capture(tmp_path / "captura", list(OPENED))
    monkeypatch.setattr(explora_kraken, "repository_commit", lambda _: COMMIT)
    monkeypatch.setattr(explora_kraken, "FAMILIES", {"tendencia": lambda: short_fichas()[0]})
    arguments = ["--familia", "todas", "--carpeta", str(root), "--comisiones", str(fees)]
    assert main([*arguments, "--salida", str(out)]) == 0
    (report,) = out.glob("*.json")
    data = json.loads(report.read_text("utf-8"))
    assert data["lectura"]["lectura"] in set(Reading)
    assert not (root / "validacion").exists() and not (root / "last/validacion").exists(), "KE1"
    given = comisiones(captura_de(fees), list(OPENED))
    shutil.rmtree(fees)
    (kept,) = (root / "informes/capturas").iterdir()
    assert comisiones(captura_de(kept), list(OPENED)) == given, "F5K3-03: without the one given"
    for name, sha in data["costes"]["captura"].items():
        assert hashlib.sha256((kept / name).read_bytes()).hexdigest() == sha
    assert kept.as_posix() in report.with_suffix(".md").read_text("utf-8")
    (record,) = (p for p in (root / "informes").iterdir() if p.name != "capturas")
    lines = (record / "escenario.jsonl").read_text("utf-8").splitlines()
    assert len(lines) == data["todos"]["total"]["recuentos"]["operaciones"]
    monkeypatch.setattr(explora_kraken, "repository_commit", repository_commit)
    arguments += ["--comisiones", str(kept), "--repositorio", str(tmp_path)]
    assert main(arguments) == 2, "no version, no report"
