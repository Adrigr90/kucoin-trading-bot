"""E5 (02 §13.2): the analysis, on the PC, of what tools/e5/extraer.sh took from the server.

Usage, from the repository root, with the extraction copied to a folder of the PC:

    uv run python -m tools.medir_e5 <folder> --desde 2026-11-18 --hasta 2026-12-06 \\
        [--salida informe_e5_datos.md]

It writes the figures of the E5 report as Markdown, each with the query it comes from. It only
reads the CSV files and the journal lines of the extraction; it never connects to anything.
It refuses an incomplete extraction: every query must have its file for every day of the
window asked for, even if that file holds only its header (E5-11).

What the data cannot show stays said next to each figure (02 §13.2, point 3): the books are
the last one kept of each minute, a biased sample; ws_volume is the WebSocket candle, not a sum
of trades; sessions end at the client's rotation of 23.5 h; and the REST headers are not kept.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    Rounded,
    localcontext,
)
from pathlib import Path
from typing import Any

Row = dict[str, str]
QUANTILE = Decimal("0.99")  # the tolerance of a tranche: this quantile of |V_r - V_s|
LOSSES = (Decimal("0.05"), Decimal("0.20"), Decimal("0.50"))  # the sensitivity
Z95 = 1.959963984540054
QUERIES = (
    "archivo_dia",
    "bytes_particiones",
    "calidad_minutos",
    "estados_minuto",
    "filas_instrumento",
    "libros_secuencias",
    "libros_tiempos",
    "mark_mensajes",
    "universo",
    "velas_latencia",
    "volumen_pares",
)
JOURNAL = "diario_grabador.jsonl"
# The header of each query, as its CSV must begin (E5-11).
HEADERS = {
    "archivo_dia": "day,tabla,filas,bytes,generation_id",
    "bytes_particiones": "tabla,particion,bytes,filas_estimadas",
    "calidad_minutos": "market,channel,flow_state,minutos,mensajes,mensajes_min,mensajes_max,"
    "anomalias,saltos,reconexiones",
    "estados_minuto": "status,candle_state,flow_state,minutos",
    "filas_instrumento": "tabla,market,symbol,depth,filas",
    "libros_secuencias": "market,depth,tras_desconexion,pares,iguales,suben,bajan",
    "libros_tiempos": "market,depth,libros,con_m,m_despues_de_p,pm_min,pm_p50,pm_p99,pm_p999,"
    "pm_max,rp_min,rp_p50,rp_p99,rp_p999,rp_max",
    "mark_mensajes": "market,symbol,flow_state,mensajes,minutos",
    "universo": "market,evaluated_at,en_universo,candidatos_l50",
    "velas_latencia": "market,evidence,state,velas,s_min,s_p50,s_p99,s_max",
    "volumen_pares": "market,symbol,open_time,state,evidence,volume,ws_volume,turnover,ws_turnover",
}
# The arithmetic of the tolerances (E5-06): a context of its own, whatever the caller's,
# with room for any value PostgreSQL gives here and every rounding trapped, so a result
# that would not be exact raises instead of changing a classification in silence.
EXACT = Context(
    prec=1000,
    Emax=MAX_EMAX,
    Emin=MIN_EMIN,
    traps=[Inexact, Rounded, InvalidOperation, DivisionByZero, Overflow],
)


def window(first: date, last: date) -> list[str]:
    return [(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]


def _csv_problem(path: Path, header: str) -> str | None:
    """Why a CSV of the extraction cannot be used, or None (E5-11). It must exist, begin with
    the exact header of its query, end with a newline, and have every row whole: a file of
    zero bytes or a row cut by an interruption is refused. A header alone is a valid day
    without rows."""
    if not path.is_file():
        return "falta"
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text:
        return "vacío (cero bytes)"
    if not text.startswith(header + "\n"):
        return "sin su cabecera"
    if not text.endswith("\n"):
        return "la última fila está cortada"
    width = header.count(",") + 1
    for number, fields in enumerate(csv.reader(text.splitlines()[1:]), start=2):
        if len(fields) != width:
            return f"la fila {number} tiene {len(fields)} campos, no {width}"
    return None


def _journal_problem(path: Path) -> str | None:
    if not path.is_file():
        return "falta"
    text = path.read_text(encoding="utf-8", errors="replace")
    if not text:
        return "vacío (cero bytes)"
    if not text.endswith("\n"):
        return "la última línea está cortada"
    for number, line in enumerate(text.splitlines(), start=1):
        try:
            json.loads(line)
        except ValueError:
            return f"la línea {number} no es JSON"
    return None


def problems(folder: Path, days: list[str]) -> list[str]:
    """Each file the window needs that is missing or cannot be used, with the reason."""
    if not folder.is_dir():
        return [f"{folder}: falta"]
    found = []
    for name in QUERIES:
        for day in days:
            problem = _csv_problem(folder / name / f"{day}.csv", HEADERS[name])
            if problem:
                found.append(f"{name}/{day}.csv: {problem}")
    problem = _journal_problem(folder / JOURNAL)
    if problem:
        found.append(f"{JOURNAL}: {problem}")
    return found


def load(folder: Path, name: str, days: list[str] | None = None) -> list[Row]:
    """The days of one query, each row with its day (the file name) as ``dia``: the days of
    the window if given, else every file."""
    paths = (
        [folder / name / f"{day}.csv" for day in days]
        if days is not None
        else sorted((folder / name).glob("*.csv"))
    )
    rows: list[Row] = []
    for path in paths:
        with path.open(encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle):
                rows.append({**row, "dia": path.stem})
    return rows


def _f(value: str) -> float:
    return float(value) if value not in ("", None) else math.nan


def _d(value: str | None) -> Decimal | None:
    """An exact decimal, or None: the tolerances never go through floating point (E5-06)."""
    if value in ("", None):
        return None
    try:
        return Decimal(value)
    except InvalidOperation:
        return None


def _span(values: Iterable[float]) -> str:
    finite = [v for v in values if not math.isnan(v)]
    if not finite:
        return "—"
    low, high = min(finite), max(finite)
    return f"{low:.1f}" if math.isclose(low, high) else f"{low:.1f} a {high:.1f}"


def _group(rows: list[Row], *keys: str) -> dict[tuple[str, ...], list[Row]]:
    groups: dict[tuple[str, ...], list[Row]] = defaultdict(list)
    for r in rows:
        groups[tuple(r[k] for k in keys)].append(r)
    return dict(groups)


# --- B1: the times of the books kept, and their sequence ----------------------------------


def book_times(rows: list[Row]) -> dict[tuple[str, ...], dict[str, Any]]:
    """By market and depth: the books, how many had M after P, and the daily percentiles
    as ranges over the days (percentiles of different days are never merged)."""
    out: dict[tuple[str, ...], dict[str, Any]] = {}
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
        }
    return out


def sequences(rows: list[Row]) -> dict[tuple[str, ...], dict[str, int]]:
    """By market, depth and whether a disconnection lay between the two known sequences:
    pairs, equal, up and down."""
    totals: dict[tuple[str, ...], dict[str, int]] = {}
    for key, group in _group(rows, "market", "depth", "tras_desconexion").items():
        totals[key] = {
            k: sum(int(r[k]) for r in group) for k in ("pares", "iguales", "suben", "bajan")
        }
    return totals


# --- B2, B31 and point 87 -------------------------------------------------------------------


def channel_minutes(rows: list[Row]) -> dict[tuple[str, ...], dict[str, int]]:
    totals: dict[tuple[str, ...], dict[str, int]] = {}
    for key, group in _group(rows, "market", "channel", "flow_state").items():
        totals[key] = {
            k: sum(int(r[k]) for r in group)
            for k in ("minutos", "mensajes", "anomalias", "saltos", "reconexiones")
        }
    return totals


def mark_frequency(rows: list[Row]) -> dict[tuple[str, ...], dict[str, int]]:
    """By market and instrument (E5-13): the minutes of the mark channel in each flow state
    and how many had exactly 60 messages, S1 apart from all of them."""
    out: dict[tuple[str, ...], dict[str, int]] = {}
    for key, group in _group(rows, "market", "symbol").items():
        s1 = [r for r in group if r["flow_state"] == "S1"]
        out[key] = {
            "minutos": sum(int(r["minutos"]) for r in group),
            "con_60": sum(int(r["minutos"]) for r in group if int(r["mensajes"]) == 60),
            "minutos_s1": sum(int(r["minutos"]) for r in s1),
            "s1_con_60": sum(int(r["minutos"]) for r in s1 if int(r["mensajes"]) == 60),
        }
    return out


@dataclass
class Sessions:
    duraciones_s: list[float] = field(default_factory=list)  # whole sessions only
    finales: Counter[str] = field(default_factory=Counter)
    censuradas_por_parada: int = 0  # cut by a stop or a restart of the recorder
    censuradas_por_ventana: int = 0  # began before the window or ended after it
    intentos_fallidos: int = 0  # disconnections of attempts that never connected


def sessions(lines: Iterable[str]) -> dict[str, Sessions]:
    """By market, from the recorder's journal (E5-10). A session runs from a ws_connected to
    the next ws_disconnected of the same run of the recorder. A stop or a start of the
    recorder (stop_recorded, recorder_started) closes what is open as censored, with no
    duration. A disconnection with failed_attempts above 0 is an attempt that never
    connected; one with 0 and no session known began before the window (censored). What is
    still open when the journal ends is censored by the window."""
    out: dict[str, Sessions] = defaultdict(Sessions)
    connected: dict[str, datetime] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        name = event.get("event")
        if name in ("stop_recorded", "recorder_started"):
            for market in list(connected):
                out[market].censuradas_por_parada += 1
                del connected[market]
            continue
        market = event.get("trade_type")
        if market is None or "timestamp" not in event:
            continue
        instant = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
        if name == "ws_connected":
            if market in connected:  # a second start without a disconnection: a restart
                out[market].censuradas_por_parada += 1
            connected[market] = instant
        elif name == "ws_disconnected":
            start = connected.pop(market, None)
            if start is None:
                if int(event.get("failed_attempts", 0)) > 0:
                    out[market].intentos_fallidos += 1
                else:
                    out[market].censuradas_por_ventana += 1
                continue
            down = event.get("down_since")
            end = datetime.fromisoformat(down) if down else instant
            cause = str(event.get("detail", "")).split(":", 1)[0] or "sin_detalle"
            out[market].duraciones_s.append((end - start).total_seconds())
            out[market].finales[cause] += 1
    for market in connected:
        out[market].censuradas_por_ventana += 1
    return dict(out)


# --- H06 and H17: the tolerances of REST against the WebSocket candle ----------------------

Pair = tuple[str, Decimal | None, Decimal | None]  # day, REST, WebSocket candle


@dataclass(frozen=True)
class Tranche:
    desde: Decimal  # lower edge, excluded (the first tranche includes 0)
    hasta: Decimal | None  # upper edge, included (None for the last)
    tolerancia: Decimal | None  # None: the sign test failed, no admissible tolerance (E5-07)
    cuantil_diagnostico: Decimal  # the 0.99 quantile of |V_r - V_s|, shown apart
    mediana: Decimal
    n_calibracion: int
    sesgo_medio: float
    sesgo_ic: tuple[float, float]
    cobertura: float | None  # validation, both positive, within the tolerance
    n_validacion: int
    sensibilidad: dict[Decimal, float]

    @property
    def estado(self) -> str:
        return "admisible" if self.tolerancia is not None else "calidad_insuficiente"


@dataclass(frozen=True)
class Zeros:
    """H17 (E5-08), in calibration and in validation."""

    ambos_cero_cal: int
    uno_cero_cal: int
    ambos_cero_val: int  # consistent by H17
    uno_cero_val: int
    uno_cero_val_dentro: int  # within the tolerance of the lowest tranche
    uno_cero_val_sin_tolerancia: int  # the lowest tranche has no admissible tolerance


@dataclass(frozen=True)
class Calibration:
    tramos: list[Tranche]
    ceros: Zeros
    validacion_evaluable: int  # validation minutes with an admissible rule
    validacion_consistente: int

    @property
    def cobertura_total(self) -> float | None:
        if not self.validacion_evaluable:
            return None
        return self.validacion_consistente / self.validacion_evaluable


def _quantile(values: list[Decimal], q: Decimal) -> Decimal:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _quartile_edges(values: list[Decimal]) -> list[Decimal]:
    return [_quantile(values, Decimal(q)) for q in ("0.25", "0.5", "0.75")]


def tolerances(pairs: list[Pair], calibration_days: set[str]) -> Calibration | None:
    """See ``_tolerances_exact``: run in the exact context, whatever the caller's (E5-06)."""
    with localcontext(EXACT):
        return _tolerances_exact(pairs, calibration_days)


def _tolerances_exact(pairs: list[Pair], calibration_days: set[str]) -> Calibration | None:
    """For one instrument and one quantity. The tranches come from the quartiles of
    max(V_s, V_r) of the calibration days with both positive; each gets the 0.99 quantile of
    |V_r - V_s| as its tolerance only if the 95 % interval of the mean of V_r - V_s contains
    0 (else it is ``calidad_insuficiente`` and the quantile is only a diagnostic). On the
    other days: the coverage of each tranche, the sensitivity to a lower WebSocket volume,
    and H17 for the minutes with a zero. Exact decimal arithmetic in the context EXACT,
    which raises on any rounding; the median is a rank, never an average. None when
    there are fewer than 8 calibration minutes with both positive."""
    zero_cal = Counter[str]()
    positive_cal: list[tuple[Decimal, Decimal]] = []
    validation: list[tuple[Decimal, Decimal]] = []
    for day, rest, ws in pairs:
        if rest is None or ws is None:
            continue
        if day in calibration_days:
            if rest == 0 and ws == 0:
                zero_cal["ambos"] += 1
            elif rest == 0 or ws == 0:
                zero_cal["uno"] += 1
            else:
                positive_cal.append((rest, ws))
        else:
            validation.append((rest, ws))
    if len(positive_cal) < 8:
        return None
    q1, q2, q3 = _quartile_edges([max(r, w) for r, w in positive_cal])
    bounds: list[tuple[Decimal, Decimal | None]] = [
        (Decimal(0), q1),
        (q1, q2),
        (q2, q3),
        (q3, None),
    ]

    def inside(pair: tuple[Decimal, Decimal], low: Decimal, high: Decimal | None) -> bool:
        size = max(pair)
        return (size > low or low == 0) and (high is None or size <= high)

    tranches: list[Tranche] = []
    positive_val = [p for p in validation if p[0] > 0 and p[1] > 0]
    for low, high in bounds:
        cal = [p for p in positive_cal if inside(p, low, high)]
        if not cal:
            continue
        diffs = [r - w for r, w in cal]
        quantile = _quantile([abs(d) for d in diffs], QUANTILE)
        floats = [float(d) for d in diffs]  # exact differences, then their statistics
        mean = statistics.fmean(floats)
        sd = statistics.stdev(floats) if len(floats) > 1 else 0.0
        half = Z95 * sd / math.sqrt(len(floats))
        admissible = mean - half <= 0 <= mean + half
        tolerance = quantile if admissible else None
        val = [p for p in positive_val if inside(p, low, high)]
        coverage = (
            sum(abs(r - w) <= tolerance for r, w in val) / len(val)
            if val and tolerance is not None
            else None
        )
        sensitivity = (
            {
                loss: sum(abs(r - w * (1 - loss)) <= tolerance for r, w in val) / len(val)
                for loss in LOSSES
            }
            if val and tolerance is not None
            else {}
        )
        tranches.append(
            Tranche(
                desde=low,
                hasta=high,
                tolerancia=tolerance,
                cuantil_diagnostico=quantile,
                mediana=_quantile([max(p) for p in cal], Decimal("0.5")),
                n_calibracion=len(cal),
                sesgo_medio=mean,
                sesgo_ic=(mean - half, mean + half),
                cobertura=coverage,
                n_validacion=len(val),
                sensibilidad=sensitivity,
            )
        )
    lowest = tranches[0].tolerancia if tranches else None
    both = sum(1 for r, w in validation if r == 0 and w == 0)
    one = [(r, w) for r, w in validation if (r == 0) != (w == 0)]
    one_within = sum(abs(r - w) <= lowest for r, w in one) if lowest is not None else 0
    evaluable = both + (len(one) if lowest is not None else 0)
    consistent = both + one_within
    for t in tranches:
        if t.tolerancia is not None and t.cobertura is not None:
            evaluable += t.n_validacion
            consistent += round(t.cobertura * t.n_validacion)
    return Calibration(
        tramos=tranches,
        ceros=Zeros(
            ambos_cero_cal=zero_cal["ambos"],
            uno_cero_cal=zero_cal["uno"],
            ambos_cero_val=both,
            uno_cero_val=len(one),
            uno_cero_val_dentro=one_within,
            uno_cero_val_sin_tolerancia=len(one) if lowest is None else 0,
        ),
        validacion_evaluable=evaluable,
        validacion_consistente=consistent,
    )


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


# --- H13: the latency of closing a candle, the bytes, and B30 -------------------------------


def close_latency(rows: list[Row]) -> dict[tuple[str, ...], dict[str, Any]]:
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
    needed = ("memoria_total", "memoria_disponible", "memoria_cache")
    for instant, m in sorted(by_instant.items()):
        slot = int((datetime.fromisoformat(instant) - start).total_seconds() // 60)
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


# --- The report -----------------------------------------------------------------------------


def _row(*cells: object) -> str:
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _table(*headers: str) -> Iterator[str]:
    yield _row(*headers)
    yield "|" + "---|" * len(headers)


def _gb(value: float) -> str:
    return f"{value / 1e9:.2f} GB"


def _books(folder: Path, days: list[str]) -> Iterator[str]:
    yield "## B1: los tiempos de los libros conservados (libros_tiempos)\n"
    yield (
        "Muestra sesgada: el último libro de cada minuto. Un libro repetido cuenta una vez "
        "dentro de cada día, no entre días (E5-02, E5-12). Rangos de los percentiles diarios, "
        "en ms.\n"
    )
    yield from _table(
        "Mercado", "Prof.", "Libros", "M tras P", "P-M p50", "P-M p99", "P-M máx",
        "Recepción-P p50", "p99", "p99,9", "máx",
    )  # fmt: skip
    for (market, depth), v in sorted(book_times(load(folder, "libros_tiempos", days)).items()):
        yield _row(
            market, depth, v["libros"], v["m_despues_de_p"], v["pm_p50"], v["pm_p99"],
            f"{v['pm_max']:.1f}", v["rp_p50"], v["rp_p99"], v["rp_p999"], f"{v['rp_max']:.1f}",
        )  # fmt: skip
    yield "\n## B1 y punto 87: la secuencia conocida, intervalo a intervalo (libros_secuencias)\n"
    yield (
        "Cada secuencia conocida frente a la anterior conocida del mismo canal, saltando los "
        "intervalos sin libro y mirando un día hacia atrás (E5-09).\n"
    )
    yield from _table(
        "Mercado", "Prof.", "Con un corte en medio", "Pares", "Iguales", "Suben", "Bajan"
    )
    found = sequences(load(folder, "libros_secuencias", days))
    for (market, depth, near), v in sorted(found.items()):
        yield _row(market, depth, near, v["pares"], v["iguales"], v["suben"], v["bajan"])


def _channels(folder: Path, days: list[str]) -> Iterator[str]:
    yield "\n## B2: el canal de mark, por instrumento (mark_mensajes)\n"
    marks = mark_frequency(load(folder, "mark_mensajes", days))
    yield from _table("Mercado", "Instrumento", "Minutos S1", "S1 con 60", "Todos", "Todos con 60")
    for (market, symbol), v in sorted(marks.items()):
        yield _row(market, symbol, v["minutos_s1"], v["s1_con_60"], v["minutos"], v["con_60"])
    yield "\n## Punto 87: canales por minuto (calidad_minutos)\n"
    yield from _table(
        "Mercado", "Canal", "Flujo", "Minutos", "Mensajes", "Anomalías", "Saltos", "Reconexiones"
    )
    for (market, channel, flow), v in sorted(
        channel_minutes(load(folder, "calidad_minutos", days)).items()
    ):
        yield _row(
            market, channel, flow, v["minutos"], v["mensajes"], v["anomalias"], v["saltos"],
            v["reconexiones"],
        )  # fmt: skip
    yield "\n## B31: las sesiones del WebSocket (diario del grabador)\n"
    yield (
        "Alcance: hasta la rotación del cliente a las 23,5 h (E5-03). Las sesiones cortadas "
        "por una parada del grabador o por la ventana no tienen duración (E5-10).\n"
    )
    lines = (folder / JOURNAL).read_text(encoding="utf-8").splitlines()
    for market, s in sorted(sessions(lines).items()):
        longest = max(s.duraciones_s, default=0.0) / 3600
        yield (
            f"- {market}: {len(s.duraciones_s)} sesiones enteras, la más larga {longest:.2f} h; "
            f"finales {dict(s.finales.most_common())}; censuradas por una parada "
            f"{s.censuradas_por_parada} y por la ventana {s.censuradas_por_ventana}; "
            f"intentos sin conectar {s.intentos_fallidos}"
        )


def _states_and_latency(folder: Path, days: list[str]) -> Iterator[str]:
    yield "\n## H12: la correspondencia de los estados (estados_minuto)\n"
    total, wrong = states(load(folder, "estados_minuto", days))
    yield f"- {total} minutos; combinaciones fuera de la tabla de 3.5: {wrong or 'ninguna'}"
    yield "\n## H13: lo que tarda en cerrarse una vela (velas_latencia), en s\n"
    yield from _table("Mercado", "Evidencia", "Velas", "p50", "p99", "máx")
    for (market, evidence), v in sorted(
        close_latency(load(folder, "velas_latencia", days)).items()
    ):
        yield _row(market, evidence, v["velas"], v["p50"], v["p99"], f"{v['max']:.1f}")


def _tolerances(folder: Path, days: list[str]) -> Iterator[str]:
    yield "\n## H06 y H17: las tolerancias, REST frente a la vela del WebSocket (volumen_pares)\n"
    yield (
        "Provisionales: sin la validación con pérdidas inyectadas (E5-01). La sensibilidad no "
        "es una validación. Un tramo cuyo sesgo con signo no contiene 0 es "
        "calidad_insuficiente y no tiene tolerancia; su cuantil es solo un diagnóstico "
        "(E5-07). Aritmética decimal exacta (E5-06).\n"
    )
    pairs = load(folder, "volumen_pares", days)
    calibration, validation = split_days(days)
    yield f"Calibración: {len(calibration)} días; validación: {len(validation)} días.\n"
    yield from _table(
        "Mercado", "Instrumento", "Magnitud", "Tramo", "Estado", "Tolerancia", "Cuantil",
        "Tol./mediana", "Cobertura", "-5 %", "-20 %", "-50 %",
    )  # fmt: skip
    totals: list[str] = []
    quantities = (("volumen", "volume", "ws_volume"), ("turnover", "turnover", "ws_turnover"))
    for (market, symbol), group in sorted(_group(pairs, "market", "symbol").items()):
        for label, rest_key, ws_key in quantities:
            data = [(r["dia"], _d(r[rest_key]), _d(r[ws_key])) for r in group]
            result = tolerances(data, calibration)
            if result is None:
                totals.append(f"- {market} {symbol} {label}: menos de 8 minutos de calibración")
                continue
            for i, t in enumerate(result.tramos, 1):
                ratio = f"{t.tolerancia / t.mediana:.4f}" if t.tolerancia is not None else "—"
                coverage = "—" if t.cobertura is None else f"{t.cobertura:.3f}"
                losses = [
                    f"{t.sensibilidad[loss]:.3f}" if loss in t.sensibilidad else "—"
                    for loss in LOSSES
                ]
                yield _row(
                    market, symbol, label, i, t.estado,
                    "—" if t.tolerancia is None else f"{t.tolerancia:.6g}",
                    f"{t.cuantil_diagnostico:.6g}", ratio, coverage, *losses,
                )  # fmt: skip
            z = result.ceros
            total = result.cobertura_total
            totals.append(
                f"- {market} {symbol} {label}: validación evaluable {result.validacion_evaluable}, "
                f"consistente {result.validacion_consistente}"
                f" ({'—' if total is None else f'{total:.3f}'}); H17: ambos cero "
                f"{z.ambos_cero_val}, uno cero {z.uno_cero_val} (dentro {z.uno_cero_val_dentro}, "
                f"sin tolerancia inferior {z.uno_cero_val_sin_tolerancia})"
            )
    yield "\nCon los ceros de H17, por instrumento:\n"
    yield from totals


def _bytes(folder: Path, days: list[str]) -> Iterator[str]:
    yield "\n## Los bytes (bytes_particiones y archivo_dia)\n"
    tables, per_day = bytes_per_day(load(folder, "bytes_particiones", days))
    for table, mean in sorted(tables.items(), key=lambda item: -item[1]):
        yield f"- {table}: {mean / 1e6:.1f} MB al día de media"
    pg_day = statistics.fmean(per_day.values()) if per_day else 0.0
    parquet_days: dict[str, int] = defaultdict(int)
    for r in load(folder, "archivo_dia", days):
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


def _memory(folder: Path) -> Iterator[str]:
    yield "\n## B30: la memoria de Oracle frente a la del servidor\n"
    readings = (
        sorted((folder / "metricas").glob("*.json")) if (folder / "metricas").is_dir() else []
    )
    reading = None
    for path in reversed(readings):
        candidate = json.loads(path.read_text(encoding="utf-8"))
        if candidate.get("serie_memoria"):
            reading = candidate
            break
    samples: list[Row] = []
    if reading is not None:
        for path in sorted((folder / "consumo").glob("consumo-*.csv")):
            with path.open(encoding="utf-8", newline="") as handle:
                samples += [r for r in csv.DictReader(handle) if r.get("valor", "").isdigit()]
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


def report(folder: Path, days: list[str]) -> Iterator[str]:
    yield "# Datos de E5 (salida de tools/medir_e5.py)\n"
    yield (
        f"Ventana pedida: {len(days)} días, del {days[0]} al {days[-1]}; todos los archivos "
        "están enteros.\n"
    )
    yield from _books(folder, days)
    yield from _channels(folder, days)
    yield from _states_and_latency(folder, days)
    yield from _tolerances(folder, days)
    yield from _bytes(folder, days)
    yield from _memory(folder)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("carpeta", type=Path)
    parser.add_argument("--desde", type=date.fromisoformat, required=True)
    parser.add_argument("--hasta", type=date.fromisoformat, required=True)
    parser.add_argument("--salida", type=Path)
    arguments = parser.parse_args(argv)
    days = window(arguments.desde, arguments.hasta)
    if not days:
        print("the window is empty", file=sys.stderr)
        return 2
    found = problems(arguments.carpeta, days)
    if found:
        print(f"unusable extraction, {len(found)} files: nothing written", file=sys.stderr)
        for line in found[:20]:
            print(f"  {line}", file=sys.stderr)
        return 1
    text = "\n".join(report(arguments.carpeta, days)) + "\n"
    if arguments.salida:
        temporary = arguments.salida.with_name(arguments.salida.name + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(arguments.salida)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
