"""The risk calibration of Kraken, the sets ``k1`` and ``k2`` (``02`` §7.12.6): the algorithm of
§6.11 and its same constants, over Kraken's data.

It is ``tools.calibrar_riesgo`` with other sources, and what does not change is not here: one
reader for every minute, no network and no clock, nothing written until everything is computed,
and never over an existing version. What changes:

* **The window of the recorder is given:** ``[G, G + 14 days)``, with G the first UTC midnight
  after the installation. ``k2``, the only extension there is, has 30 days.
* **The development has two series,** last and mark, and ``b_d`` is the greater of the two
  sources, as ``g`` always was.
* **There is no trade tape.** Kraken gives a candle for every minute; one without trades is flat
  at the last price, in the history and in the recorder.
* **``T_max``** comes from the F3 engine with the contracts of the universe and the fee that the
  recorder captured, and with candles that inherit their open (KS3).
* **There is no Spot,** so its table of fees is empty.

Use: ``python -m tools.calibrar_kraken --version k1 --desde 2027-01-08 --extraccion <carpeta>
--historico <carpeta> --commit-extraccion <commit> --captura <carpeta nueva>``, from a clean
checkout. ``--comisiones <carpeta>`` gives the fees when the recorder kept none.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Final

from kbot.backtest.explore import FAMILIES, Reader
from kbot.backtest.fees import Fee
from kbot.backtest.partitions import DEVELOPMENT, segments
from kbot.backtest.reader import read_minutes
from kbot.capa import captura
from kbot.core.instancia import KRAKEN
from kbot.core.jcs import canonicalize
from kbot.history.coverage import EligibilitySpan
from kbot.limits import RiskLimits, parse_dm_limits
from kbot.risk.params import GTauPoint, RiskParameters, SideValues, SpotFeeTable
from kbot.strategies.version import (
    SHA256,
    NoVersion,
    code_identity,
    params_hash,
    repository_commit,
    risk_version,
    strategy_version,
)
from tools import calibrar_riesgo as base
from tools.calibracion import desarrollo, grabador, horizonte, nucleo
from tools.calibracion.estadisticos import CENSURADA
from tools.calibracion.lector import VENTANAS, FueraDeVentana, Lector, Ventana
from tools.calibrar_riesgo import EntradaNoValida, Salida, write

FORMAT: Final = "kbot calibración del riesgo de Kraken 1"
DIAS: Final[Mapping[str, int]] = {"k1": 14, "k2": 30}  # there is no third one
MARK: Final = "desarrollo_mark"
MINIMO: Final = 3  # instruments: below them, once, the longer window
MARKET: Final = "FUTURES"
ARCHIVO: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")  # the name of a file and no path


@dataclass(frozen=True)
class Entradas:
    version: str
    desde: date  # G
    extraccion: Path
    historico: Path  # with its folders ``last`` and ``mark``
    repositorio: Path
    commit: str
    codigo: str
    commit_extraccion: str
    comisiones: Path | None = None  # a capture by hand, only if the recorder kept none

    @property
    def ventana(self) -> Ventana:
        start = datetime.combine(self.desde, time(), UTC)
        return Ventana(start, start + timedelta(days=DIAS[self.version]))


def _check(e: Entradas) -> None:
    if e.version not in DIAS:
        raise EntradaNoValida(f"las versiones de Kraken son {', '.join(DIAS)}: {e.version!r}")
    for name, commit in (("commit", e.commit), ("commit de la extracción", e.commit_extraccion)):
        if not base.COMMIT.fullmatch(commit):
            raise EntradaNoValida(f"{name}: 40 caracteres hexadecimales, no {commit!r}")
    if not SHA256.fullmatch(e.codigo):
        raise EntradaNoValida(f"identidad del código: 64 caracteres hexadecimales, no {e.codigo!r}")


def _opened(text: str) -> datetime:
    """Kraken's ``openingDate``."""
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise EntradaNoValida(f"una apertura sin su zona: {text!r}")
    return moment.astimezone(UTC)


def distintos(what: str, keys: Sequence[tuple[str, str]]) -> None:
    """Each instrument once: what is counted is instruments, and not rows (F5K2-10)."""
    if repeated := sorted({key for key in keys if keys.count(key) > 1}):
        raise EntradaNoValida(f"{what}: instrumentos repetidos: {repeated}")


def universo(folder: Path, corte: datetime) -> list[tuple[str, str]]:
    """As ``calibrar_riesgo.universe``, of Futures only and with no instrument twice, nor once in
    and once out."""
    rows = grabador.rows(folder / "universo.csv.gz")
    distintos("el universo", [(row["market"], row["symbol"]) for row in rows])
    members = base.universe(folder, corte)
    if any(market != MARKET for market, _ in members):
        raise EntradaNoValida("el universo de Kraken solo tiene Futures")
    return members


def metadatos(folder: Path, members: Sequence[tuple[str, str]]) -> base.Metadatos:
    """As ``calibrar_riesgo.metadata``: what the recorder noted of each contract. The base keeps
    its books in coins, and its ``multiplier`` says the coins of what a book counts."""
    wanted = set(members)
    observations: dict[tuple[str, str], list[tuple[datetime, Fraction]]] = {k: [] for k in wanted}
    openings: dict[tuple[str, str], set[datetime]] = {}
    for row in grabador.rows(folder / "metadatos.csv.gz"):
        key = (row["market"], row["symbol"])
        if key not in wanted:
            raise EntradaNoValida(f"metadatos de un instrumento fuera del universo: {key}")
        moment = grabador.instant(row["observed_at"])
        observations[key].append((moment, Fraction(Decimal(row["multiplier"]))))
        if row["first_open_date"]:
            openings.setdefault(key, set()).add(_opened(row["first_open_date"]))
    opened = {}
    for key, seen in openings.items():
        if len(seen) != 1:
            raise EntradaNoValida(f"{key}: apertura en conflicto: {sorted(seen)}")
        (opened[key],) = seen
    return base.Metadatos(observations, opened)


@dataclass(frozen=True)
class Comision:
    """The only taker fee of Kraken's linear tables, and the capture it comes from."""

    tomador: Decimal
    respuestas: Mapping[str, captura.Respuesta]
    archivos: Mapping[str, bytes]  # the answers as they came, and their index
    huella: str  # of its row, or of the texts of the one by hand
    identidades: Mapping[captura.Par, str]  # as the F5 reads them when it adopts the set
    a_mano: bool = False

    @property
    def tabla(self) -> captura.Respuesta:
        return self.respuestas[captura.KRAKEN_FEES]

    def registro(self) -> dict[str, object]:
        """With the form that the F5 compares with the files before it takes the set
        (``kbot.capa.parametros``, §7.5.9)."""
        return {
            "indice": hashlib.sha256(self.archivos[captura.INDEX]).hexdigest(),
            "archivos": {
                name: {"url": r.url, "recibido": r.recibido.isoformat(), "sha256": r.sha256}
                for name, r in sorted(self.respuestas.items())
            },
            "fila": self.huella,
        } | ({"origen": "a mano"} if self.a_mano else {})


def comision(folder: Path, ventana: Ventana, a_mano: Path | None = None) -> Comision:
    """The last daily capture of the recorder before the cut, read as the F5 reads it; or the one
    made by hand (``kbot.kraken.comisiones_publicas``), only when the recorder kept none."""
    csv.field_size_limit(1 << 26)  # its answers are long: all the contracts of Kraken
    found = list(grabador.rows(folder / "comisiones.csv.gz"))
    if a_mano is not None:
        if found:
            raise captura.CapturaNoValida("el grabador trae su captura: la de a mano sobra")
        return _a_mano(a_mano, ventana)
    if len(found) != 1:
        raise captura.CapturaNoValida(f"la extracción trae {len(found)} capturas, y no una")
    (row,) = found
    if grabador.instant(row["received_at"]) >= ventana.fin:
        raise captura.CapturaNoValida("la captura no es anterior al corte")
    if hashlib.sha256(row["body"].encode()).hexdigest() != row["body_sha256"]:
        raise captura.CapturaNoValida("la captura no es la que se guardó")
    try:
        said = json.loads(row["body"])
    except ValueError as error:
        raise captura.CapturaNoValida(f"la captura no se lee: {error}") from error
    if not isinstance(said, dict) or not all(isinstance(t, str) for t in said.values()):
        raise captura.CapturaNoValida("la captura no es de textos con su nombre")
    return _leida({name: text.encode() for name, text in said.items()}, row["body_sha256"])


def _a_mano(folder: Path, ventana: Ventana) -> Comision:
    """Each answer received within the window of the recorder: none is of after the cut, nor of
    before the prices that go with it."""
    try:
        files = {p.name: p.read_bytes() for p in sorted(folder.iterdir())}
        texts = {name: body.decode() for name, body in files.items()}
        read = _leida(files, hashlib.sha256(canonicalize(texts)).hexdigest())
        outside = [n for n, r in read.respuestas.items() if not ventana.contiene(r.recibido)]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise captura.CapturaNoValida(f"la captura a mano no se lee: {error!r}") from error
    if outside:
        raise captura.CapturaNoValida(f"no se recibió dentro de la ventana: {sorted(outside)}")
    return replace(read, a_mano=True)


def _leida(files: Mapping[str, bytes], huella: str) -> Comision:
    if wrong := sorted(name for name in files if not ARCHIVO.fullmatch(name)):
        raise captura.CapturaNoValida(f"no son nombres de archivo: {wrong}")
    answers = captura.index(files)
    if extra := sorted(files.keys() - answers.keys() - {captura.INDEX}):
        raise captura.CapturaNoValida(f"su índice no los nombra: {extra}")
    if captura.KRAKEN_FEES not in answers:
        raise captura.CapturaNoValida(f"falta en la captura: {captura.KRAKEN_FEES}")
    known = captura.identidades(files)  # what the adoption will read, or it is not a capture
    rate = captura.kraken_taker_rate(files[captura.KRAKEN_FEES])
    return Comision(rate, answers, files, huella, known)


def horizontes(
    e: Entradas,
    lector: Lector,
    inner: Reader,
    members: Sequence[tuple[str, str]],
    evidence: Mapping[tuple[str, str], Sequence[EligibilitySpan]],
    fee: Comision,
) -> tuple[dict[str, dict[str, int]], dict[str, object]]:
    """``T_max`` of each family with the parameters it has: its trades over the development of the
    contracts of the universe that were open in it."""
    rate, table = fee.tomador, fee.tabla
    fees = {(m, s): Fee(m, s, rate, table.url, table.recibido) for m, s in members}
    t_max: dict[str, dict[str, int]] = {}
    record: dict[str, object] = {}
    for family, make in FAMILIES.items():
        ficha = make()
        params = ficha.params.as_json()
        engine_version, version = strategy_version(e.commit, params), risk_version(e.codigo, params)
        found = horizonte.t_max(
            desarrollo.futures_trades(
                [ficha],
                e.commit,
                e.historico / "last",
                members,
                fees,
                universe=f"{e.version}: el de la extracción",
                evidence=evidence,
                lector=lector,
                inner=inner,
                hereda_apertura=True,
            ).get((family, engine_version), [])
        )
        if found.seconds is not None:
            t_max[family] = {version: found.seconds}
        record[family] = {
            "version": version,
            "version_motor": engine_version,
            "hash_parametros": params_hash(params),
            "comision_tomador": str(rate),
            "contratos": [symbol for _, symbol in members],
            "tramos": [
                {
                    "nombre": s.name,
                    "desde": s.window.start.isoformat(),
                    "hasta": s.window.end.isoformat(),
                    "calentamiento_desde": s.warmup_from.isoformat(),
                }
                for s in segments(DEVELOPMENT)
            ],
            "operaciones": found.trades,
            "censuradas": found.censored,
            "segundos": found.seconds,
            "razon": found.reason,
        }
    return t_max, record


@dataclass(frozen=True)
class Medido:
    """What was measured, before anything is decided with it."""

    ventanas: Mapping[str, Ventana]
    extraccion: Mapping[str, object]
    comision: Comision
    limites: RiskLimits
    dm: Path
    t_max: dict[str, dict[str, int]]
    familias: dict[str, object]
    lector: Mapping[str, object]
    historico: Mapping[str, object]
    resultados: Sequence[nucleo.Resultado]
    filas: Sequence[dict[str, object]]


def calibrate(e: Entradas, inner: Reader = read_minutes) -> Salida:
    """Everything, in memory. Raises ``FueraDeVentana`` or ``EntradaNoValida`` on a bad input."""
    return decide(e, measure(e, inner))


def measure(e: Entradas, inner: Reader = read_minutes) -> Medido:
    """Each contract of the universe, and the horizons of the families."""
    _check(e)
    development = VENTANAS[desarrollo.SOURCE]
    windows = {desarrollo.SOURCE: development, MARK: development, grabador.SOURCE: e.ventana}
    corte, rejilla = e.ventana.fin, grabador.Rejilla(e.ventana)
    lector = Lector(windows)
    asked: dict[str, list[desarrollo.Request]] = {"last": [], "mark": []}
    readers = {serie: desarrollo.recording(inner, noted) for serie, noted in asked.items()}
    extraction = base.extraction_files(e.extraccion)
    fee = comision(e.extraccion, e.ventana, e.comisiones)
    members = universo(e.extraccion, corte)
    meta = metadatos(e.extraccion, members)
    evidence = {key: base.evidence_of(key, meta.opened, corte) for key in members}
    dm = e.repositorio / base.DM
    limits = parse_dm_limits(dm.read_text("utf-8"))
    capital = Fraction(limits.initial_capital_usdt)
    # one opened after the development has nothing in it; one that does not say when, does
    lived = [k for k in members if k not in meta.opened or meta.opened[k] < development.fin]
    t_max, t_max_record = horizontes(e, lector, readers["last"], lived, evidence, fee)

    recorded = grabador.load_candles(e.extraccion, lector, evidence, set(members), rejilla)
    channels = grabador.channels(e.extraccion, rejilla, solo_5=True)
    chosen = {k: v for k, v in channels.items() if k in set(members)}
    costs = grabador.book_costs(e.extraccion, lector, chosen, meta.observations, capital, rejilla)

    results: list[nucleo.Resultado] = []
    rows: list[dict[str, object]] = []
    for key in members:
        market, symbol = key
        rec, own_costs = recorded[key], costs.get(key, [])
        last = mark = None
        if key in lived:
            last = desarrollo.series(
                e.historico / "last", market, symbol, evidence[key], lector, readers["last"]
            )
            mark = desarrollo.series(
                e.historico / "mark", market, symbol, evidence[key], lector, readers["mark"], MARK
            )
        result = nucleo.measure(
            nucleo.Entrada(
                market,
                symbol,
                nucleo.Fuente(rec.datos, rec.excluded),
                None if last is None else nucleo.Fuente(last.candles, last.excluded),
                rec.marks,
                own_costs,
                marks_desarrollo=None if mark is None else [c and c.close for c in mark.candles],
            )
        )
        results.append(result)
        opened = meta.opened.get(key)
        rows.append(
            {
                "mercado": market,
                "simbolo": symbol,
                "dentro": result.inside,
                "por_que_fuera": result.why_outside,
                "apertura": None if opened is None else opened.isoformat(),
                "desarrollo_aplicable": key in lived,
                "canal": base._channel(chosen.get(key)),
                "libros": {
                    "muestras": len(own_costs),
                    "censurados": sum(1 for c in own_costs if c.cost is CENSURADA),
                },
                "contradicciones": {
                    "grabador": rec.contradictions,
                    "desarrollo": None if last is None else last.contradictions,
                    "desarrollo_mark": None if mark is None else mark.contradictions,
                },
                "g_tau": {str(t): str(v) for t, v in sorted(result.g_tau.items())},
                "medidas": base._matrix(result),
            }
        )

    return Medido(
        ventanas=windows,
        extraccion=extraction,
        comision=fee,
        limites=limits,
        dm=dm,
        t_max=t_max,
        familias=t_max_record,
        lector=lector.registro(),
        historico={
            serie: base.history_files(e.historico / serie, noted) for serie, noted in asked.items()
        },
        resultados=results,
        filas=rows,
    )


def decide(e: Entradas, m: Medido) -> Salida:
    """The set, its record and its figures. With less than ``MINIMO`` instruments there is no set
    (§7.12.6), and the record and the figures say it (F5K2-08). They are distinct ones, and each
    has its fee in the capture: without it the simulated would not enter in it (F5K2-10, 11)."""
    fee = m.comision
    distintos("las medidas", [(r.market, r.symbol) for r in m.resultados])
    inside = [r for r in m.resultados if r.inside]
    if missing := [r.symbol for r in inside if (r.market, r.symbol) not in fee.identidades]:
        raise captura.CapturaNoValida(f"la captura no da la comisión de {missing}")
    totals = nucleo.global_values(inside)
    maps = nucleo.rounded(m.resultados)
    params = conjunto = huella = None
    if totals is not None and len(inside) >= MINIMO:
        params = RiskParameters(
            version=e.version,
            exchange=KRAKEN,
            s_min=maps["s_min"],
            kappa=maps["kappa"],
            k_atr=maps["k_atr"],
            b_d={s: SideValues(long=v["long"], short=v["short"]) for s, v in maps["b_d"].items()},  # type: ignore[index, attr-defined]
            g_1m=maps["g_1m"],
            g_tau=tuple(GTauPoint(tau_seconds=t, g=g) for t, g in totals.g_tau),
            g_val=totals.g_val,
            g_cont=totals.g_cont,
            t_max_seconds=m.t_max,
            spot_fee_table=SpotFeeTable(
                source="sin contado (§7.12.3)",
                fetched_at=fee.tabla.recibido.astimezone(UTC).isoformat(),
                class_rates={},
                pairs={},
            ),
            **base.CONVENTIONS,  # type: ignore[arg-type]
        )
        conjunto = canonicalize(params.model_dump())
        huella = params.fingerprint()
        if RiskParameters.model_validate_json(conjunto).fingerprint() != huella:
            raise AssertionError("the set does not round-trip through its canonical JSON")

    registro: dict[str, object] = {
        "formato": FORMAT,
        "version": e.version,
        "plaza": KRAKEN,
        "ventanas": {
            name: {"inicio": w.inicio.isoformat(), "fin": w.fin.isoformat()}
            for name, w in sorted(m.ventanas.items())
        },
        "corte": e.ventana.fin.isoformat(),
        "extraccion": {"commit": e.commit_extraccion, "archivos": m.extraccion},
        "captura": fee.registro(),
        "historico": m.historico,
        "limites": {
            "archivo": base.DM.as_posix(),
            "sha256": base.sha256(m.dm),
            "huella": m.limites.fingerprint(),
            "initial_capital_usdt": str(m.limites.initial_capital_usdt),
        },
        "t_max": {"commit_motor": e.commit, "familias": m.familias},
        "commit_herramienta": e.commit,
        "lector": m.lector,
        "conjunto": None
        if huella is None
        else {"archivo": (base.SETS / f"parametros_{e.version}.json").as_posix(), "huella": huella},
    }
    cifras: dict[str, object] = {
        "formato": FORMAT,
        "version": e.version,
        "comision_tomador": str(fee.tomador),
        "instrumentos": list(m.filas),
        "dentro": [r.symbol for r in inside],
        "globales": None
        if totals is None
        else {
            "g_tau": {str(t): str(g) for t, g in totals.g_tau},
            "g_val": str(totals.g_val),
            "g_cont": str(totals.g_cont),
            "convenciones": {k: str(v) for k, v in base.CONVENTIONS.items()},
        },
        "t_max": m.familias,
        "conjunto": huella,
    }
    return Salida(e.version, conjunto, huella, registro, cifras, params)


def que_sigue(out: Salida) -> str | None:
    """What §7.12.6 says of a set with less than three instruments."""
    inside = len(out.cifras["dentro"])  # type: ignore[arg-type]
    if inside >= MINIMO:
        return None
    if out.version == "k1":
        return f"quedan {inside} instrumentos: se repite una vez, k2, con 30 días"
    return f"quedan {inside} instrumentos con 30 días: se informa, y no hay una tercera"


def run(
    e: Entradas, root: Path, carpeta: Path, inner: Reader = read_minutes
) -> tuple[Salida, list[Path]]:
    """Compute everything, then write it under ``root``, and in ``carpeta``, that is new, the files
    of the capture, for ``/etc/kbot`` on the server: an error writes nothing."""
    if carpeta.exists():
        raise EntradaNoValida(f"la carpeta de la captura ya está: {carpeta}")
    measured = measure(e, inner)
    out = decide(e, measured)
    written = write(out, root)
    carpeta.mkdir(parents=True)
    for name, body in sorted(measured.comision.archivos.items()):  # its names, when it was read
        (carpeta / name).write_bytes(body)
        written.append(carpeta / name)
    return out, written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="La calibración del riesgo de Kraken")
    parser.add_argument("--version", required=True)
    parser.add_argument("--desde", type=date.fromisoformat, required=True, help="G, §7.12.6")
    parser.add_argument("--extraccion", type=Path, required=True)
    parser.add_argument("--historico", type=Path, required=True)
    parser.add_argument("--commit-extraccion", required=True)
    parser.add_argument("--captura", type=Path, required=True, help="carpeta nueva, sus comisiones")
    parser.add_argument(
        "--comisiones", type=Path, help="captura a mano, si el grabador no guardó ninguna"
    )
    parser.add_argument("--repositorio", type=Path, default=Path())
    given = parser.parse_args(argv)
    try:
        commit = repository_commit(given.repositorio)
        codigo = code_identity(given.repositorio, commit)
    except NoVersion as error:
        print(f"sin versión no hay calibración: {error}", file=sys.stderr)
        return 2
    entradas = Entradas(
        given.version,
        given.desde,
        given.extraccion,
        given.historico,
        given.repositorio,
        commit,
        codigo,
        given.commit_extraccion,
        given.comisiones,
    )
    try:
        out, written = run(entradas, given.repositorio, given.captura)
    except (FueraDeVentana, EntradaNoValida, captura.CapturaNoValida) as error:
        print(f"la calibración se detiene sin escribir nada: {error}", file=sys.stderr)
        return 4
    for path in written:
        print(path.as_posix())
    if out.huella is not None:
        print(f"huella del conjunto {out.version}: {out.huella}")
    if (after := que_sigue(out)) is not None:
        print(after, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
