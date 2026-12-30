"""The exploratory evaluation of the families over Kraken's Futures (``02`` §12.7)::

    python -m kbot.backtest.explora_kraken --familia todas --carpeta C:/kbot_historico_kraken \
        --comisiones <captura>

It is ``kbot.backtest.explore`` with the history and the fees of Kraken, and what is of KuCoin is
not here. What it adds:

* **Only the development,** and there is no way to ask for another partition (KE1).
* **No network:** the fees come from a capture (``kbot.kraken.comisiones_publicas``), checked
  against its index.
* **The candles inherit their open** (KS3), and each trade has at its side the adverse scenario of
  §12.7.4 and the supposed funding of §12.7.3.
* **Two universes:** the contracts with market, which the reading is made with, and all of them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import structlog

from kbot.backtest import adverso, informe_kraken, report
from kbot.backtest.adverso import Adverse, Extremes
from kbot.backtest.explore import ALL, FAMILIES, REPORTS, evaluate, write_record
from kbot.backtest.fees import Fee
from kbot.backtest.partitions import DEVELOPMENT, VALIDATION_START, SealedPartition, Segment
from kbot.backtest.position import Trade
from kbot.backtest.reader import Read, read_minutes
from kbot.backtest.report import Evaluation, Piece
from kbot.capa.captura import INDEX, KRAKEN_FEES, Archivos, identidades, index
from kbot.history import store
from kbot.history.coverage import EligibilitySpan
from kbot.kraken.traductor import simbolo
from kbot.market.timeutil import EPOCH, MINUTE
from kbot.strategies.ficha import Ficha
from kbot.strategies.version import NoVersion, repository_commit

MARKET: Final = "FUTURES"
LAST: Final = "last"
MARK: Final = "mark"
DAY: Final = timedelta(days=1)
DECISIONS: Final = "ninguna: la lectura de §12.7.5 estaba fijada antes de esta ejecución."

log = structlog.get_logger("kbot.backtest")


class EntradaNoValida(Exception):
    """An input that is not what it says: there is no report."""


# --- what is read -----------------------------------------------------------------------


def aperturas(root: Path) -> tuple[dict[str, datetime], list[str]]:
    """The opening of each contract, from the answers kept with the history, and their hashes."""
    files = sorted((root / "contratos").glob("instruments_*.json"))
    if not files:
        raise EntradaNoValida("la historia no tiene la respuesta de sus contratos")
    opened: dict[str, datetime] = {}
    hashes = []
    for path in files:
        body = path.read_bytes()
        found = hashlib.sha256(body).hexdigest()
        if path.with_suffix(".sha256").read_text("ascii").strip() != found:
            raise EntradaNoValida(f"{path.name}: no es la respuesta que se guardó")
        hashes.append(found)
        for item in json.loads(body)["instruments"]:
            symbol, text = simbolo(item["symbol"]), item.get("openingDate")
            if symbol is None or text is None:
                continue
            moment = datetime.fromisoformat(text)
            if moment.tzinfo is None:
                raise EntradaNoValida(f"{symbol}: una apertura sin su zona: {text!r}")
            if opened.setdefault(symbol, moment.astimezone(UTC)) != moment:
                raise EntradaNoValida(f"{symbol}: apertura en conflicto")
    return opened, hashes


def contratos(root: Path) -> list[str]:
    """The contracts of the history: the same ones in its two series."""
    found = [sorted(p.name for p in (root / s / MARKET).iterdir()) for s in (LAST, MARK)]
    if found[0] != found[1] or not found[0]:
        raise EntradaNoValida("last y mark no tienen los mismos contratos")
    return found[0]


def captura_de(folder: Path) -> Archivos:
    """The index of a capture and the answers it names, as they came and checked against it."""
    files = {path.name: path.read_bytes() for path in sorted(folder.iterdir())}
    return {name: files[name] for name in (INDEX, *sorted(index(files)))}


def conserva(files: Archivos, folder: Path) -> Path:
    """The whole capture beside the records, once for all the families (F5K3-03)."""
    target = folder / hashlib.sha256(files[INDEX]).hexdigest()[:12]
    if target.exists():
        if captura_de(target) != files:
            raise EntradaNoValida(f"{target} no es la captura que dice su nombre")
        return target
    target.mkdir(parents=True)
    for name, body in files.items():
        (target / name).write_bytes(body)
    return target


def comisiones(files: Archivos, symbols: Sequence[str]) -> dict[tuple[str, str], Fee]:
    table, rates = index(files)[KRAKEN_FEES], identidades(files)
    if missing := [s for s in symbols if (MARKET, s) not in rates]:
        raise EntradaNoValida(f"la captura no tiene la comisión de {missing}")
    origin = f"{table.url} (SHA-256 {table.sha256})"
    return {
        (MARKET, s): Fee(MARKET, s, Decimal(rates[(MARKET, s)]), origin, table.recibido)
        for s in symbols
    }


def lector(opened: Mapping[str, datetime]) -> Callable[[Path, str, str, datetime, datetime], Read]:
    """The reader of F3-E5 that stops at the end of the development (KE1), without the minutes
    before the opening of the contract."""

    def read(root: Path, market: str, symbol: str, start: datetime, end: datetime) -> Read:
        if end > VALIDATION_START:
            raise SealedPartition(f"[{start}, {end}) is past the development")
        found = read_minutes(root, market, symbol, start, end)
        minutes = [m for m in found.minutes if m.candle.open_time >= opened[symbol]]
        return Read(minutes, found.invalid_days, found.states)

    return read


def _days(start: datetime, end: datetime) -> list[date]:
    first = datetime.combine(start.date(), time(), UTC)
    return [(first + i * DAY).date() for i in range(math.ceil((end - first) / DAY))]


@dataclass(frozen=True, slots=True)
class Actividad:
    """The eligible minutes of a contract in the development, and those with some trade."""

    elegibles: int
    con_operaciones: int

    @property
    def con_mercado(self) -> bool:
        return adverso.with_market(self.con_operaciones, self.elegibles)


def actividad(
    root: Path, symbol: str, opened: datetime, windows: Sequence[Segment]
) -> Actividad:  # fmt: skip
    """Over every eligible minute of the windows, whether or not it has its candle."""
    eligible = traded = 0
    for window in (s.window for s in windows):
        start = max(window.start, opened)
        start += (EPOCH - start) % MINUTE  # the first whole minute
        if start >= window.end:
            continue
        eligible += (window.end - start) // MINUTE
        for day in _days(start, window.end):
            if store.read_day(root / LAST, MARKET, symbol, day)[0] is None:
                continue
            traded += sum(
                1
                for c in store.read_candles(root / LAST, MARKET, symbol, day)
                if start <= c.open_time < window.end and c.volume > 0
            )
    return Actividad(eligible, traded)


def extremos(
    root: Path, series: str, symbol: str, minutes: set[datetime]
) -> dict[datetime, Extremes]:
    """The candles of those minutes in one of the series. The missing ones are not here."""
    out = {}
    for day in sorted({m.date() for m in minutes}):
        if store.read_day(root / series, MARKET, symbol, day)[0] is None:
            continue
        for c in store.read_candles(root / series, MARKET, symbol, day):
            if c.open_time in minutes:
                out[c.open_time] = Extremes(float(c.low), float(c.high))
    return out


# --- what is computed -------------------------------------------------------------------

Clave = tuple[str, datetime]  # the contract and the entry: a family has one position in each


def escenarios(root: Path, pieces: Sequence[Piece]) -> dict[Clave, Adverse]:
    """The adverse scenario of every trade."""
    out: dict[Clave, Adverse] = {}
    for piece in pieces:
        trades = piece.run.trades if piece.run is not None else ()
        minutes = {m for t in trades for m in (t.entry_minute, t.exit_minute)}
        last = extremos(root, LAST, piece.symbol, minutes)
        mark = extremos(root, MARK, piece.symbol, minutes)
        for t in trades:
            found = adverso.adverse(t, t.net_r, last, mark, piece.fee.costs())
            out[(piece.symbol, t.entry_minute)] = found
    return out


def _trades(pieces: Sequence[Piece]) -> list[tuple[str, Trade]]:
    return [(p.symbol, t) for p in pieces if p.run is not None for t in p.run.trades]


def cifras(pieces: Sequence[Piece], valued: Mapping[Clave, Adverse]) -> dict[str, Any]:
    """The figures of the report of F3-E5, and those that this one adds."""
    trades = _trades(pieces)
    seen = [valued[(s, t.entry_minute)] for s, t in trades]
    out = report.figures(pieces)
    out["resultados"]["escenario_adverso"] = report.summary(
        [(t.exit_minute, a.net_r) for (_, t), a in zip(trades, seen, strict=True)]
    )
    out["resultados"]["financiacion_supuesta"] = report.summary(
        [(t.exit_minute, t.net_r - adverso.funding_r(t)) for _, t in trades]
    )
    out["horas_medias"] = sum(adverso.hours(t) for _, t in trades) / len(trades) if trades else None
    out["minutos_sin_mark"] = sum(a.without_mark for a in seen)
    return out


def lectura(
    pieces: Sequence[Piece], valued: Mapping[Clave, Adverse], windows: Sequence[Segment]
) -> dict[str, Any]:
    """The reading of §12.7.5, with everything it comes from."""
    trades = _trades(pieces)
    base = [t.net_r for _, t in trades]
    scenario = [valued[(s, t.entry_minute)].net_r for s, t in trades]
    folds = [
        [t.net_r for _, t in _trades([p for p in pieces if p.segment == s.name])] for s in windows
    ]
    weeks = adverso.weekly(
        [(t.exit_minute, t.net_r) for _, t in trades],
        windows[0].window.start,
        windows[-1].window.end,
    )
    # One that cannot be calculated is not positive. In the development there are weeks for all.
    indicators = [adverso.stability(weeks, g) if len(weeks) > g else None for g in adverso.BLOCKS]
    return {
        "lectura": adverso.reading(base, scenario, folds, [i or 0.0 for i in indicators]).value,
        "operaciones": len(base),
        "media_base": math.fsum(base) / len(base) if base else None,
        "media_escenario": math.fsum(scenario) / len(scenario) if scenario else None,
        "tramos_positivos": sum(1 for f in folds if math.fsum(f) > 0),
        "tramos": len(folds),
        "semanas": len(weeks),
        "indicadores": {str(g): i for g, i in zip(adverso.BLOCKS, indicators, strict=True)},
    }


def contenido(
    evaluation: Evaluation,
    valued: Mapping[Clave, Adverse],
    activity: Mapping[str, Actividad],
    hashes: Sequence[str],
    captura: Archivos,
) -> dict[str, Any]:
    """The JSON of the report: that of F3-E5, with all the contracts, and what this one adds."""
    data = report.content(evaluation)
    traded = [p for p in evaluation.pieces if activity[p.symbol].con_mercado]
    data["formato"] = informe_kraken.FORMATO
    data["costes"]["funding"] = "sin la financiación real (§12.7.3)"
    data["costes"]["financiacion_supuesta_por_hora"] = format(adverso.FUNDING_HOUR, "f")
    data["costes"]["captura"] = {
        name: hashlib.sha256(body).hexdigest() for name, body in sorted(captura.items())
    }
    data["contratos_sha256"] = list(hashes)
    data["actividad"] = {
        symbol: {
            "minutos_elegibles": a.elegibles,
            "con_operaciones": a.con_operaciones,
            "con_mercado": a.con_mercado,
        }
        for symbol, a in sorted(activity.items())
    }
    data["lectura"] = lectura(traded, valued, evaluation.segments)
    for name, pieces in (("con_mercado", traded), ("todos", evaluation.pieces)):
        data[name] = {
            "total": cifras(pieces, valued),
            "por_tramo": {
                s.name: cifras([p for p in pieces if p.segment == s.name], valued)
                for s in evaluation.segments
            },
        }
    data["por_contrato"] = {
        symbol: cifras([p for p in evaluation.pieces if p.symbol == symbol], valued)
        for symbol in sorted(activity)
    }
    for repeated in ("total", "por_tramo", "por_instrumento", "tramos_con_r_neto_positivo"):
        del data[repeated]
    return data


def explora(
    fichas: Sequence[Ficha],
    commit: str,
    root: Path,
    captura: Archivos,
    *,
    windows: Sequence[Segment] | None = None,
) -> list[tuple[Evaluation, dict[str, Any], dict[Clave, Adverse]]]:
    """Every family over every contract of the history. ``windows``, for the tests."""
    symbols = contratos(root)
    opened, hashes = aperturas(root)
    if missing := [s for s in symbols if s not in opened]:
        raise EntradaNoValida(f"no se sabe cuándo abrieron {missing}")
    fees = comisiones(captura, symbols)
    evaluations = evaluate(
        fichas,
        commit,
        DEVELOPMENT,
        root / LAST,
        [(MARKET, s) for s in symbols],
        fees,
        universe=f"los {len(symbols)} contratos de la historia de Kraken",
        decisions=DECISIONS,
        evidence={
            (MARKET, s): (
                EligibilitySpan(EPOCH, opened[s], False, "openingDate"),
                EligibilitySpan(opened[s], VALIDATION_START, True, "openingDate"),
            )
            for s in symbols
        },
        windows=windows,
        reader=lector(opened),
        hereda_apertura=True,
    )
    chosen = evaluations[0].segments
    activity = {s: actividad(root, s, opened[s], chosen) for s in symbols}
    out = []
    for evaluation in evaluations:
        valued = escenarios(root, evaluation.pieces)
        out.append((evaluation, contenido(evaluation, valued, activity, hashes, captura), valued))
    return out


def _registra(target: Path, valued: Mapping[Clave, Adverse]) -> None:
    """The scenario of each trade, beside the full record."""
    with (target / "escenario.jsonl").open("w", encoding="utf-8", newline="\n") as file:
        for (symbol, entry), a in sorted(valued.items()):
            line = {
                "simbolo": symbol,
                "entrada": entry.isoformat(),
                "precio_entrada": a.entry_price,
                "precio_salida": a.exit_price,
                "r_neto": a.net_r,
                "minutos_sin_mark": a.without_mark,
            }
            file.write(json.dumps(line) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Las fichas sobre los Futures de Kraken")
    parser.add_argument("--familia", choices=[*FAMILIES, ALL], required=True)
    parser.add_argument("--carpeta", type=Path, required=True, help="la historia de Kraken")
    parser.add_argument("--comisiones", type=Path, required=True, help="la captura de comisiones")
    parser.add_argument("--repositorio", type=Path, default=Path())
    parser.add_argument("--salida", type=Path, default=REPORTS)
    given = parser.parse_args(argv)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.INFO))
    try:
        commit = repository_commit(given.repositorio)
    except NoVersion as error:
        print(f"sin versión no hay informe: {error}", file=sys.stderr)
        return 2
    names = list(FAMILIES) if given.familia == ALL else [given.familia]
    fichas = [FAMILIES[name]() for name in names]
    captura, records = captura_de(given.comisiones), given.carpeta / "informes"
    done = explora(fichas, commit, given.carpeta, captura)
    kept = conserva(captura, records / "capturas")
    for evaluation, data, valued in done:
        record = write_record(evaluation, records)
        _registra(record, valued)
        path = informe_kraken.escribe(evaluation.name, data, given.salida, record, kept)
        log.info("explore_report", family=evaluation.family, report=str(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
