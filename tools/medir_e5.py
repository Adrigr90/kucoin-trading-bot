"""E5 (02 §13.2): the analysis, on the PC, of what tools/e5/extraer.sh took from the server.

Usage, from the repository root, with the extraction copied to a folder of the PC:

    uv run python -m tools.medir_e5 <folder> [--salida informe_e5_datos.md]

It writes the figures of the E5 report as Markdown, each with the query it comes from. It only
reads the CSV files and the journal lines of the extraction; it never connects to anything.

What the data cannot show stays said next to each figure (02 §13.2, point 3): the books are
the last one kept of each minute, a biased sample; ws_volume is the WebSocket candle, not a sum
of trades; sessions end at the client's rotation of 23.5 h; and the REST headers are not kept.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

Row = dict[str, str]
QUANTILE = 0.99  # the tolerance of a tranche: this quantile of |V_r - V_s| in calibration
NOMINAL = QUANTILE  # the coverage the validation should reach
LOSSES = (0.05, 0.20, 0.50)  # the sensitivity: the WebSocket volume reduced by these shares
Z95 = 1.959963984540054


def load(folder: Path, name: str) -> list[Row]:
    """All the days of one query, each row with its day (the file name) as ``dia``."""
    rows: list[Row] = []
    for path in sorted((folder / name).glob("*.csv")):
        with path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                rows.append({**row, "dia": path.stem})
    return rows


def _f(value: str) -> float:
    return float(value) if value not in ("", None) else math.nan


def _span(values: Iterable[float]) -> str:
    finite = [v for v in values if not math.isnan(v)]
    if not finite:
        return "—"
    low, high = min(finite), max(finite)
    return f"{low:.1f}" if math.isclose(low, high) else f"{low:.1f} a {high:.1f}"


# --- B1: the times of the books kept, and their sequence ----------------------------------


def book_times(rows: list[Row]) -> dict[tuple[str, str], dict[str, Any]]:
    """By market and depth: the books, how many had M after P, and the daily percentiles
    as ranges over the days (percentiles of different days are never merged)."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for key, group in _group(rows, "market", "depth").items():
        out[key] = {
            "libros": sum(int(r["libros"]) for r in group),
            "m_despues_de_p": sum(int(r["m_despues_de_p"]) for r in group),
            "pm_p50": _span(_f(r["pm_p50"]) for r in group),
            "pm_p99": _span(_f(r["pm_p99"]) for r in group),
            "pm_max": max(_f(r["pm_max"]) for r in group),
            "rp_p50": _span(_f(r["rp_p50"]) for r in group),
            "rp_p99": _span(_f(r["rp_p99"]) for r in group),
            "rp_p999": _span(_f(r["rp_p999"]) for r in group),
            "rp_max": max(_f(r["rp_max"]) for r in group),
            "dias": len(group),
        }
    return out


def sequences(rows: list[Row]) -> dict[tuple[str, str, str], dict[str, int]]:
    """By market, depth and whether a disconnection was near: pairs, equal, up and down."""
    totals: dict[tuple[str, str, str], dict[str, int]] = {}
    for key, group in _group(rows, "market", "depth", "tras_desconexion").items():
        totals[key] = {
            k: sum(int(r[k]) for r in group) for k in ("pares", "iguales", "suben", "bajan")
        }
    return totals


# --- B2, B31 and point 87 -------------------------------------------------------------------


def channel_minutes(rows: list[Row]) -> dict[tuple[str, str, str], dict[str, int]]:
    totals: dict[tuple[str, str, str], dict[str, int]] = {}
    for key, group in _group(rows, "market", "channel", "flow_state").items():
        totals[key] = {
            k: sum(int(r[k]) for r in group)
            for k in ("minutos", "mensajes", "anomalias", "saltos", "reconexiones")
        }
    return totals


def mark_frequency(rows: list[Row]) -> dict[str, dict[str, Any]]:
    """By market: the S1 minutes of the mark channel and how many had exactly 60 messages."""
    out: dict[str, dict[str, Any]] = {}
    for (market,), group in _group(rows, "market").items():
        s1 = [r for r in group if r["flow_state"] == "S1"]
        minutes = sum(int(r["minutos"]) for r in s1)
        sixty = sum(int(r["minutos"]) for r in s1 if int(r["mensajes"]) == 60)
        other = Counter(
            {int(r["mensajes"]): int(r["minutos"]) for r in s1 if int(r["mensajes"]) != 60}
        )
        out[market] = {"minutos_s1": minutes, "con_60": sixty, "otros": dict(other)}
    return out


@dataclass
class Sessions:
    duraciones_s: list[float] = field(default_factory=list)
    finales: Counter[str] = field(default_factory=Counter)
    intentos_fallidos: int = 0


def sessions(lines: Iterable[str]) -> dict[str, Sessions]:
    """By market, from the recorder's journal: each session from its ws_connected to the next
    ws_disconnected (how long it lasted and how it ended, by the class of its detail), and the
    disconnections of attempts that never connected."""
    out: dict[str, Sessions] = defaultdict(Sessions)
    connected: dict[str, datetime] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        market = event.get("trade_type")
        if market is None or "timestamp" not in event:
            continue
        instant = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
        if event.get("event") == "ws_connected":
            connected[market] = instant
        elif event.get("event") == "ws_disconnected":
            cause = str(event.get("detail", "")).split(":", 1)[0] or "sin_detalle"
            start = connected.pop(market, None)
            if start is None:
                out[market].intentos_fallidos += 1
                continue
            down = event.get("down_since")
            end = datetime.fromisoformat(down) if down else instant
            out[market].duraciones_s.append((end - start).total_seconds())
            out[market].finales[cause] += 1
    return dict(out)


# --- H06 and H17: the tolerances of REST against the WebSocket candle ----------------------


@dataclass(frozen=True)
class Tranche:
    desde: float  # lower edge, excluded (the first tranche includes 0)
    hasta: float  # upper edge, included (math.inf for the last)
    tolerancia: float
    mediana: float
    n_calibracion: int
    sesgo_medio: float
    sesgo_ic: tuple[float, float]
    sesgo_ok: bool
    cobertura: float | None  # in validation, the share within the tolerance
    n_validacion: int
    sensibilidad: dict[float, float]  # loss -> share that still looks consistent


def _quartiles(values: list[float]) -> list[float]:
    ordered = sorted(values)
    return [
        ordered[min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1)] for q in (0.25, 0.5, 0.75)
    ]


def _quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def tolerances(
    pairs: list[tuple[str, float, float]], calibration_days: set[str]
) -> tuple[list[Tranche], dict[str, int]]:
    """For one instrument and one quantity: ``pairs`` are (day, REST, WebSocket candle). The
    tranches come from the quartiles of max(V_s, V_r) of the calibration days with both
    positive; each tranche gets the 0.99 quantile of |V_r - V_s|, the sign test of its mean
    (95 % interval), its median volume, and, on the other days, the coverage and the
    sensitivity to a lower WebSocket volume. The minutes with a zero follow H17 and are
    counted apart."""
    zeros = Counter[str]()
    positive_cal: list[tuple[float, float]] = []
    positive_val: list[tuple[float, float]] = []
    for day, rest, ws in pairs:
        if math.isnan(rest) or math.isnan(ws):
            continue
        if rest == 0 and ws == 0:
            zeros["ambos_cero"] += 1
        elif rest == 0 or ws == 0:
            zeros["uno_cero"] += 1
        else:
            (positive_cal if day in calibration_days else positive_val).append((rest, ws))
    if len(positive_cal) < 8:
        return [], dict(zeros)
    edges = [0.0, *_quartiles([max(r, w) for r, w in positive_cal]), math.inf]
    tranches = []
    for low, high in itertools.pairwise(edges):

        def inside(pair: tuple[float, float], low: float = low, high: float = high) -> bool:
            size = max(pair)
            return (size > low or low == 0.0) and size <= high

        cal = [p for p in positive_cal if inside(p)]
        if not cal:
            continue
        diffs = [r - w for r, w in cal]
        tolerance = _quantile([abs(d) for d in diffs], QUANTILE)
        mean = statistics.fmean(diffs)
        sd = statistics.stdev(diffs) if len(diffs) > 1 else 0.0
        half = Z95 * sd / math.sqrt(len(diffs))
        val = [p for p in positive_val if inside(p)]
        coverage = sum(abs(r - w) <= tolerance for r, w in val) / len(val) if val else None
        sensitivity = (
            {
                loss: sum(abs(r - w * (1 - loss)) <= tolerance for r, w in val) / len(val)
                for loss in LOSSES
            }
            if val
            else {}
        )
        tranches.append(
            Tranche(
                desde=low,
                hasta=high,
                tolerancia=tolerance,
                mediana=statistics.median(max(p) for p in cal),
                n_calibracion=len(cal),
                sesgo_medio=mean,
                sesgo_ic=(mean - half, mean + half),
                sesgo_ok=mean - half <= 0 <= mean + half,
                cobertura=coverage,
                n_validacion=len(val),
                sensibilidad=sensitivity,
            )
        )
    return tranches, dict(zeros)


def split_days(days: Iterable[str]) -> tuple[set[str], set[str]]:
    """The first two thirds of the days calibrate; the rest validate."""
    ordered = sorted(set(days))
    cut = (2 * len(ordered)) // 3
    return set(ordered[:cut]), set(ordered[cut:])


# --- H12: the correspondence of the states (02 §3.5) ----------------------------------------


def state_allowed(status: str, candle: str, flow: str) -> bool:
    if candle in ("cerrada_cruzada", "cerrada_rest"):
        return status == "datos"
    if candle == "discrepante":
        return status == "datos" and flow == "S1"
    if candle == "ausencia_sin_trades_probable":
        return status == "sin_operaciones_probable" and flow == "S1"
    if candle == "ausencia_no_verificable":
        return status in ("hueco", "sin_explicar") and flow in ("S2", "S3")
    if candle in ("abierta", "pendiente_estabilizacion"):
        return status == "sin_explicar"
    return False


def states(rows: list[Row]) -> tuple[int, list[tuple[str, str, str, int]]]:
    """The minutes in total, and each combination that the table of 3.5 does not allow."""
    total = 0
    combos: Counter[tuple[str, str, str]] = Counter()
    for r in rows:
        total += int(r["minutos"])
        combos[(r["status"], r["candle_state"], r["flow_state"])] += int(r["minutos"])
    wrong = [(*k, n) for k, n in sorted(combos.items()) if not state_allowed(*k)]
    return total, wrong


# --- H13: the latency of closing a candle, and the bytes ----------------------------------


def close_latency(rows: list[Row]) -> dict[tuple[str, str], dict[str, Any]]:
    out = {}
    for key, group in _group(rows, "market", "evidence").items():
        out[key] = {
            "velas": sum(int(r["velas"]) for r in group),
            "p50": _span(_f(r["s_p50"]) for r in group),
            "p99": _span(_f(r["s_p99"]) for r in group),
            "max": max(_f(r["s_max"]) for r in group),
        }
    return out


def bytes_per_day(rows: list[Row]) -> tuple[dict[str, float], dict[str, int]]:
    """The mean bytes per day of each table in PostgreSQL, and the total of each day."""
    by_table: dict[str, list[int]] = defaultdict(list)
    by_day: dict[str, int] = defaultdict(int)
    for r in rows:
        by_table[r["tabla"]].append(int(r["bytes"]))
        by_day[r["dia"]] += int(r["bytes"])
    return {t: statistics.fmean(v) for t, v in by_table.items()}, dict(by_day)


def projection(pg_day: float, parquet_day: float, hot_days: int = 90) -> dict[str, float]:
    """A year: the hot days in PostgreSQL and 365 days of Parquet, in bytes."""
    return {"postgresql": pg_day * hot_days, "parquet_anual": parquet_day * 365}


def _group(rows: list[Row], *keys: str) -> dict[tuple[str, ...], list[Row]]:
    groups: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    for r in rows:
        groups[tuple(r[k] for k in keys)].append(r)
    return dict(groups)


def _gb(value: float) -> str:
    return f"{value / 1e9:.2f} GB"


def memory_pairs(reading: dict[str, Any], samples: list[Row]) -> list[tuple[float, float, float]]:
    """Each consumption sample of the window of an Oracle reading that has an Oracle value in
    its minute: (Oracle %, used without the cache %, used with the cache %). Without the cache
    is (total - available) / total; with it, that plus the page cache."""
    series = reading.get("serie_memoria")
    if not series:
        return []
    start = datetime.fromisoformat(series["desde"])
    values = series["valores"]
    by_instant: dict[str, dict[str, int]] = defaultdict(dict)
    for r in samples:
        if r["ambito"] == "maquina":
            by_instant[r["instante"]][r["medida"]] = int(r["valor"])
    out = []
    for instant, m in sorted(by_instant.items()):
        slot = int((datetime.fromisoformat(instant) - start).total_seconds() // 60)
        needed = ("memoria_total", "memoria_disponible", "memoria_cache")
        if not 0 <= slot < len(values) or values[slot] is None or not all(k in m for k in needed):
            continue
        total = m["memoria_total"]
        without = 100 * (total - m["memoria_disponible"]) / total
        with_cache = min(100.0, without + 100 * m["memoria_cache"] / total)
        out.append((float(values[slot]), without, with_cache))
    return out


def pearson(xs: list[float], ys: list[float]) -> float:
    if len(xs) < 2 or statistics.pstdev(xs) == 0 or statistics.pstdev(ys) == 0:
        return math.nan
    return statistics.correlation(xs, ys)


def _memory(folder: Path) -> Iterator[str]:
    readings = (
        sorted((folder / "metricas").glob("*.json")) if (folder / "metricas").exists() else []
    )
    samples: list[Row] = []
    for path in sorted((folder / "consumo").glob("consumo-*.csv")) if readings else []:
        with path.open(encoding="utf-8", newline="") as handle:
            samples += [
                r for r in csv.DictReader(handle) if r.get("valor", "").lstrip("-").isdigit()
            ]
    reading = next(
        (
            json.loads(p.read_text(encoding="utf-8"))
            for p in reversed(readings)
            if "serie_memoria" in p.read_text(encoding="utf-8")
        ),
        None,
    )
    yield "\n## B30: la memoria de Oracle frente a la del servidor\n"
    pairs = memory_pairs(reading, samples) if reading else []
    if not pairs:
        yield "- Sin pares: falta una lectura con la serie al minuto (E4D-03) o el consumo."
        return
    oracle = [p[0] for p in pairs]
    for label, index in (("sin la caché", 1), ("con la caché", 2)):
        other = [p[index] for p in pairs]
        gap = statistics.fmean(abs(a - b) for a, b in zip(oracle, other, strict=True))
        yield (
            f"- {label}: {len(pairs)} pares, diferencia media {gap:.2f} puntos, "
            f"correlación {pearson(oracle, other):.3f}"
        )


def _row(*cells: object) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _table(*headers: str) -> Iterator[str]:
    yield _row(*headers)
    yield "|" + "---|" * len(headers)


def _books(folder: Path) -> Iterator[str]:
    yield "## B1: los tiempos de los libros conservados (libros_tiempos)\n"
    yield (
        "Muestra sesgada: el último libro de cada minuto, sin repetidos (E5-02). Rangos de los "
        "percentiles diarios, en ms.\n"
    )
    yield from _table(
        "Mercado",
        "Prof.",
        "Libros",
        "M tras P",
        "P-M p50",
        "P-M p99",
        "P-M máx",
        "Recepción-P p50",
        "p99",
        "p99,9",
        "máx",
    )
    for (market, depth), v in sorted(book_times(load(folder, "libros_tiempos")).items()):
        yield _row(
            market,
            depth,
            v["libros"],
            v["m_despues_de_p"],
            v["pm_p50"],
            v["pm_p99"],
            f"{v['pm_max']:.1f}",
            v["rp_p50"],
            v["rp_p99"],
            v["rp_p999"],
            f"{v['rp_max']:.1f}",
        )
    yield "\n## B1 y punto 87: la secuencia del libro vigente (libros_secuencias)\n"
    yield from _table("Mercado", "Prof.", "Tras desconexión", "Pares", "Iguales", "Suben", "Bajan")
    for (market, depth, near), v in sorted(sequences(load(folder, "libros_secuencias")).items()):
        yield _row(market, depth, near, v["pares"], v["iguales"], v["suben"], v["bajan"])


def _channels(folder: Path) -> Iterator[str]:
    yield "\n## B2: el canal de mark (mark_mensajes)\n"
    for market, v in sorted(mark_frequency(load(folder, "mark_mensajes")).items()):
        share = v["con_60"] / v["minutos_s1"] if v["minutos_s1"] else math.nan
        yield (
            f"- {market}: {v['con_60']} de {v['minutos_s1']} minutos S1 con 60 mensajes "
            f"({share:.4%}); otros: {v['otros'] or 'ninguno'}"
        )
    yield "\n## Punto 87: canales por minuto (calidad_minutos)\n"
    yield from _table(
        "Mercado", "Canal", "Flujo", "Minutos", "Mensajes", "Anomalías", "Saltos", "Reconexiones"
    )
    found = channel_minutes(load(folder, "calidad_minutos"))
    for (market, channel, flow), v in sorted(found.items()):
        yield _row(
            market,
            channel,
            flow,
            v["minutos"],
            v["mensajes"],
            v["anomalias"],
            v["saltos"],
            v["reconexiones"],
        )
    journal = folder / "diario_grabador.jsonl"
    if journal.exists():
        yield "\n## B31: las sesiones del WebSocket (diario del grabador)\n"
        yield "Alcance: hasta la rotación del cliente a las 23,5 h (E5-03).\n"
        lines = journal.read_text(encoding="utf-8").splitlines()
        for market, s in sorted(sessions(lines).items()):
            longest = max(s.duraciones_s, default=0.0) / 3600
            yield (
                f"- {market}: {len(s.duraciones_s)} sesiones, la más larga {longest:.2f} h; "
                f"finales {dict(s.finales.most_common())}; "
                f"intentos sin conectar {s.intentos_fallidos}"
            )


def _states_and_latency(folder: Path) -> Iterator[str]:
    yield "\n## H12: la correspondencia de los estados (estados_minuto)\n"
    total, wrong = states(load(folder, "estados_minuto"))
    yield f"- {total} minutos; combinaciones fuera de la tabla de 3.5: {wrong or 'ninguna'}"
    yield "\n## H13: lo que tarda en cerrarse una vela (velas_latencia), en s\n"
    yield from _table("Mercado", "Evidencia", "Velas", "p50", "p99", "máx")
    for (market, evidence), v in sorted(close_latency(load(folder, "velas_latencia")).items()):
        yield _row(market, evidence, v["velas"], v["p50"], v["p99"], f"{v['max']:.1f}")


def _tolerances(folder: Path) -> Iterator[str]:
    yield "\n## H06 y H17: las tolerancias, REST frente a la vela del WebSocket (volumen_pares)\n"
    yield (
        "Provisionales: sin la validación con pérdidas inyectadas (E5-01). La sensibilidad no "
        "es una validación.\n"
    )
    pairs = load(folder, "volumen_pares")
    calibration, validation = split_days(r["dia"] for r in pairs)
    yield f"Calibración: {len(calibration)} días; validación: {len(validation)} días.\n"
    yield from _table(
        "Mercado",
        "Instrumento",
        "Magnitud",
        "Tramo",
        "Tolerancia",
        "Tol./mediana",
        "Sesgo",
        "Cobertura",
        "-5 %",
        "-20 %",
        "-50 %",
    )
    quantities = (("volumen", "volume", "ws_volume"), ("turnover", "turnover", "ws_turnover"))
    for (market, symbol), group in sorted(_group(pairs, "market", "symbol").items()):
        for label, rest_key, ws_key in quantities:
            data = [(r["dia"], _f(r[rest_key]), _f(r[ws_key])) for r in group]
            tranches, _zeros = tolerances(data, calibration)
            for i, t in enumerate(tranches, 1):
                ratio = t.tolerancia / t.mediana if t.mediana else math.nan
                coverage = "—" if t.cobertura is None else f"{t.cobertura:.3f}"
                losses = [f"{t.sensibilidad.get(loss, math.nan):.3f}" for loss in LOSSES]
                bias = "contiene 0" if t.sesgo_ok else "NO contiene 0"
                yield _row(
                    market,
                    symbol,
                    label,
                    i,
                    f"{t.tolerancia:.6g}",
                    f"{ratio:.4f}",
                    bias,
                    coverage,
                    *losses,
                )


def _bytes(folder: Path) -> Iterator[str]:
    yield "\n## Los bytes (bytes_particiones y archivo_dia)\n"
    tables, per_day = bytes_per_day(load(folder, "bytes_particiones"))
    for table, mean in sorted(tables.items(), key=lambda item: -item[1]):
        yield f"- {table}: {mean / 1e6:.1f} MB al día de media"
    pg_day = statistics.fmean(per_day.values()) if per_day else 0.0
    parquet_days: dict[str, int] = defaultdict(int)
    for r in load(folder, "archivo_dia"):
        parquet_days[r["dia"]] += int(r["bytes"])
    parquet_day = statistics.fmean(parquet_days.values()) if parquet_days else 0.0
    year = projection(pg_day, parquet_day)
    yield f"- PostgreSQL: {pg_day / 1e6:.1f} MB al día de media ({len(per_day)} días)"
    yield (
        f"- Parquet: {parquet_day / 1e6:.1f} MB al día de media "
        f"({len(parquet_days)} días archivados)"
    )
    yield (
        f"- Proyección: {_gb(year['postgresql'])} con 90 días en PostgreSQL y "
        f"{_gb(year['parquet_anual'])} de Parquet al año"
    )


def report(folder: Path) -> Iterator[str]:
    yield "# Datos de E5 (salida de tools/medir_e5.py)\n"
    days = sorted({r["dia"] for r in load(folder, "calidad_minutos")})
    first, last = (days[0], days[-1]) if days else ("—", "—")
    yield f"Días: {len(days)}, del {first} al {last}.\n"
    yield from _books(folder)
    yield from _channels(folder)
    yield from _states_and_latency(folder)
    yield from _tolerances(folder)
    yield from _bytes(folder)
    yield from _memory(folder)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("carpeta", type=Path)
    parser.add_argument("--salida", type=Path)
    arguments = parser.parse_args(argv)
    text = "\n".join(report(arguments.carpeta)) + "\n"
    if arguments.salida:
        arguments.salida.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
