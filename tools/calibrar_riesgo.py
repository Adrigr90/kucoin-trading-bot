"""The risk calibration of F4-E4 (``02`` §6.11): from the extraction of the recorder, the
capture of fees, the development of F3 and the summary of the trade tape to the versioned set,
its record and its figures.

* **Without network and without the clock.** Nothing here asks KuCoin or reads the time:
  the same inputs give the same bytes, the set and its fingerprint (§6.11.2).
* **One reader.** Every market minute, of the recorder and of the development, also those of
  the F3 engine for ``T_max``, passes ``Lector``: one outside its authorised window stops the
  tool before it writes anything.
* **Nothing written until everything is computed.** The three files are written at the end,
  and never over an existing one: a version is written once.
* **No default values.** An instrument without every coverage has no key; a family and
  version without ``T_max`` has none; without any instrument in the set there is no set.

Use: ``python -m tools.calibrar_riesgo --version v1 --extraccion <carpeta> --captura <carpeta>
--historico <carpeta> --cinta <archivo> --commit-extraccion <commit>``, from a clean checkout
(its commit is the one of the tool and of the F3 engine; ``T_max`` goes by the version for the
risk of each family, the identity of the executable code of that commit and the hash of its
parameters, §6.11.12).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Final

from kbot.backtest.explore import FAMILIES, Reader
from kbot.backtest.fees import Fee
from kbot.backtest.partitions import DEVELOPMENT, HISTORY_END, segments
from kbot.backtest.reader import read_minutes
from kbot.core.jcs import canonicalize
from kbot.history import store
from kbot.history.__main__ import CONTRACTS, load_contracts
from kbot.history.coverage import EligibilitySpan
from kbot.history.universe import evidence as f3_evidence
from kbot.history.universe import load
from kbot.limits import parse_dm_limits
from kbot.market.timeutil import EPOCH
from kbot.risk.params import GTauPoint, RiskParameters, SideValues
from kbot.strategies.version import (
    SHA256,
    NoVersion,
    code_identity,
    params_hash,
    repository_commit,
    risk_version,
    strategy_version,
)
from tools.calibracion import cinta as cintas
from tools.calibracion import comisiones, desarrollo, grabador, horizonte, nucleo
from tools.calibracion.estadisticos import CENSURADA, round_up_6
from tools.calibracion.lector import CORTE, VENTANAS, FueraDeVentana, Lector
from tools.calibracion.medidas import Dato

FORMAT: Final = "kbot calibración del riesgo 2"
DM: Final = Path("docs/especificacion/01_Documento_Maestro.md")
EXPLORATORY: Final = Path("docs/informes/exploratorio")
SETS: Final = Path("config/riesgo")
RECORDS: Final = Path("docs/informes/calibracion")
VERSION: Final = re.compile(r"v[1-9][0-9]*")
COMMIT: Final = re.compile(r"[0-9a-f]{40}")

#: The values that do not come out of a statistic (§6.11.6): conventions, not measures.
CONVENTIONS: Final[Mapping[str, object]] = {
    "m_safe": Decimal("0.01"),
    "tau_fresh_seconds": 10,
    "tau_max_seconds": nucleo.TAU_MAX,
    "tau_indet_seconds": nucleo.TAU_INDET,
    "reservation_ttl_seconds": 30,
    "tau_exec_seconds": 12,
    "w_rho_seconds": 30 * 86400,
    "c_min_pct": Decimal("80"),
}


class EntradaNoValida(Exception):
    """An input that does not prove what it should: the tool stops and writes nothing."""


@dataclass(frozen=True)
class Entradas:
    """Everything the set depends on (§6.11.2)."""

    version: str
    extraccion: Path
    captura: Path
    historico: Path
    cinta: Path  # the summary of the trade tape (§6.11.13)
    repositorio: Path  # the Documento Maestro, the exploratory reports and the F3 universes
    commit: str  # the code that runs: this tool and the F3 engine
    codigo: str  # the identity of the executable code of ``commit`` (§6.11.12, F4E4-17)
    commit_extraccion: str


@dataclass
class Salida:
    """What the tool writes, already computed."""

    version: str
    conjunto: bytes | None
    huella: str | None
    registro: dict[str, object]
    cifras: dict[str, object]
    params: RiskParameters | None = field(default=None, repr=False)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _text(value: Fraction | None) -> str | None:
    return None if value is None else str(value)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


# --- the inputs -------------------------------------------------------------------------


def extraction_files(folder: Path) -> dict[str, str]:
    """The SHA-256 of each CSV of the extraction, checked against its ``huellas.txt``."""
    listed: dict[str, str] = {}
    for line in (folder / "huellas.txt").read_text("utf-8").splitlines():
        digest, _, name = line.partition("  ")
        listed[name.removeprefix("./")] = digest
    found = {p.relative_to(folder).as_posix(): sha256(p) for p in sorted(folder.rglob("*.csv.gz"))}
    if found != listed:
        differ = sorted(set(found.items()) ^ set(listed.items()))
        raise EntradaNoValida(f"la extracción no coincide con huellas.txt: {differ[:5]}")
    return found


def universe(folder: Path, corte: datetime = CORTE) -> list[tuple[str, str]]:
    """The instruments of the last universe before the cut (§6.11.4)."""
    out = []
    evaluated = set()
    for row in grabador.rows(folder / "universo.csv.gz"):
        evaluated.add(grabador.instant(row["evaluated_at"]))
        if row["in_universe"] == "t":
            out.append((row["market"], row["symbol"]))
    if len(evaluated) != 1 or not max(evaluated) < corte:
        raise EntradaNoValida(f"el universo no es una sola evaluación anterior a C: {evaluated}")
    return sorted(out)


@dataclass
class Metadatos:
    """The observations of each instrument and the opening of each Futures contract."""

    observations: dict[tuple[str, str], list[tuple[datetime, Fraction]]]
    opened: dict[tuple[str, str], datetime]


def metadata(
    folder: Path, captured: Sequence[comisiones.Instrumento], members: Sequence[tuple[str, str]]
) -> Metadatos:
    """The rows of ``market.instruments`` and the instruments of the capture (§6.11.3): the
    observations of the ``multiplier`` and the ``firstOpenDate`` of each contract. Two
    different openings of one contract stop the tool: none of them is chosen."""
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
            opened = datetime.fromtimestamp(int(row["first_open_date"]) / 1000, UTC)
            openings.setdefault(key, set()).add(opened)
    for item in captured:
        key = (item.market, item.symbol)
        if key not in wanted:
            continue
        observations[key].append((item.recibido, Fraction(item.multiplier)))
        if item.first_open is not None:
            openings.setdefault(key, set()).add(item.first_open)
    opened = {}
    for key, seen in openings.items():
        if len(seen) != 1:
            raise EntradaNoValida(f"{key}: firstOpenDate en conflicto: {sorted(seen)}")
        (opened[key],) = seen
    return Metadatos(observations, opened)


def evidence_of(
    key: tuple[str, str], opened: Mapping[tuple[str, str], datetime], corte: datetime = CORTE
) -> list[EligibilitySpan]:
    """The only evidence of a minute outside the population: the opening of a contract."""
    moment = opened.get(key) if key[0] == "FUTURES" else None
    if moment is None:
        return []
    return [
        EligibilitySpan(EPOCH, moment, False, "firstOpenDate"),
        EligibilitySpan(moment, corte, True, "firstOpenDate"),
    ]


DAY: Final = timedelta(days=1)
MINUTE: Final = timedelta(minutes=1)


def history_files(root: Path, requests: Sequence[desarrollo.Request]) -> dict[str, object]:
    """The files of the F3 history the reader opened, and no other (F4E4-15).

    The days of each span asked of the reader, as it walks them; each one checked inside the
    development **before** any of its files is opened, or the tool stops. Per instrument: its
    days, one SHA-256 over the sorted names and SHA-256 of their ``.parquet`` and ``.json``,
    and apart the SHA-256 of its requested windows (``solicitado.json``, structural, which the
    reader reads); and the file of the contract openings."""
    window = VENTANAS[desarrollo.SOURCE]
    chosen: dict[tuple[str, str], set[date]] = {}
    for market, symbol, start, end in requests:
        day = start.astimezone(UTC).date()
        while (opening := datetime.combine(day, time(), UTC)) < end:
            if not (window.contiene(opening) and window.contiene(opening + DAY - MINUTE)):
                raise FueraDeVentana(f"histórico {market} {symbol}: {day} no es del desarrollo")
            chosen.setdefault((market, symbol), set()).add(day)
            day += DAY
    out: dict[str, object] = {}
    for (market, symbol), days in sorted(chosen.items()):
        listing = [
            f"{path.name} {sha256(path)}\n"
            for day in sorted(days)
            for path in store.paths(root, market, symbol, day)
            if path.exists()
        ]
        requested = root / market / symbol / store.REQUESTED
        out[f"{market} {symbol}"] = {
            "dias": len(days),
            "primero": min(days).isoformat(),
            "ultimo": max(days).isoformat(),
            "archivos": len(listing),
            "huella": (
                hashlib.sha256("".join(listing).encode("utf-8")).hexdigest() if listing else None
            ),
            "solicitado": sha256(requested) if requested.exists() else None,
        }
    contracts = root / CONTRACTS
    out[CONTRACTS] = sha256(contracts) if contracts.exists() else None
    return out


def capture_record(folder: Path) -> dict[str, object]:
    """The capture as an input of the record: its index and each answer with its URL, its
    original reception time and its SHA-256 (``comisiones.index`` checks them)."""
    answers = comisiones.index(folder)
    return {
        "indice": sha256(folder / comisiones.INDEX),
        "archivos": {
            name: {
                "url": r.url,
                "recibido": r.recibido.isoformat(),
                "sha256": sha256(folder / name),
            }
            for name, r in sorted(answers.items())
        },
    }


# --- T_max --------------------------------------------------------------------------------


def _report(repo: Path, family: str, hashed: str) -> Path | None:
    """The exploratory report of the development of ``family`` with these parameters."""
    found = []
    for path in sorted((repo / EXPLORATORY).glob(f"{family}_{DEVELOPMENT}_*.json")):
        data = json.loads(path.read_text("utf-8"))
        if data.get("particion") == DEVELOPMENT and data.get("hash_parametros") == hashed:
            found.append(path)
    if len(found) > 1:
        raise EntradaNoValida(f"{family}: más de un informe exploratorio con sus parámetros")
    return found[0] if found else None


def _spans_match(data: Mapping[str, object]) -> bool:
    written = data.get("tramos")
    expected = [
        {
            "nombre": s.name,
            "desde": s.window.start.isoformat(),
            "hasta": s.window.end.isoformat(),
            "calentamiento_desde": s.warmup_from.isoformat(),
        }
        for s in segments(DEVELOPMENT)
    ]
    return written == expected


def horizons(
    e: Entradas, lector: Lector, inner: Reader
) -> tuple[dict[str, dict[str, int]], dict[str, object]]:
    """``T_max`` of each family (§6.11.6): its Futures trades over the universe and the
    development spans of its exploratory report, run by the engine of ``e.commit``, under the
    version for the risk of the family (``e.codigo`` and the hash, §6.11.12)."""
    t_max: dict[str, dict[str, int]] = {}
    record: dict[str, object] = {}
    opened = load_contracts(e.historico)
    for family, make in FAMILIES.items():
        ficha = make()
        params = ficha.params.as_json()
        hashed = params_hash(params)
        engine_version = strategy_version(e.commit, params)
        version = risk_version(e.codigo, params)
        path = _report(e.repositorio, family, hashed)
        if path is None:
            record[family] = {
                "version": version,
                "version_motor": engine_version,
                "hash_parametros": hashed,
                "segundos": None,
                "razon": "sin_informe_exploratorio",
            }
            continue
        data = json.loads(path.read_text("utf-8"))
        if not _spans_match(data):
            raise EntradaNoValida(f"{path.name}: sus tramos no son los del desarrollo")
        universe_path = e.repositorio / str(data["universo"])
        members = load(universe_path)
        instruments = [(m.market, m.symbol) for m in members.instruments if m.market == "FUTURES"]
        fees = {}
        for item in data["costes"]["comisiones"]:  # type: ignore[index]
            key = (item["mercado"], item["simbolo"])
            if key in instruments:
                fees[key] = Fee(
                    key[0],
                    key[1],
                    Decimal(item["comision_tomador"]),
                    item["origen"],
                    datetime.fromisoformat(item["leida"]),
                )
        evidence = {
            (m, s): f3_evidence(members, m, s, first_open=opened, until=HISTORY_END)
            for m, s in instruments
        }
        trades = desarrollo.futures_trades(
            [ficha],
            e.commit,
            e.historico,
            instruments,
            fees,
            universe=str(data["universo"]),
            evidence=evidence,
            lector=lector,
            inner=inner,
        ).get((family, engine_version), [])
        found = horizonte.t_max(trades)
        if found.seconds is not None:
            t_max[family] = {version: found.seconds}
        record[family] = {
            "version": version,
            "version_motor": engine_version,
            "hash_parametros": hashed,
            "informe": {
                "archivo": path.relative_to(e.repositorio).as_posix(),
                "sha256": sha256(path),
            },
            "universo": {"archivo": str(data["universo"]), "sha256": sha256(universe_path)},
            "tramos": data["tramos"],
            "operaciones": found.trades,
            "censuradas": found.censored,
            "segundos": found.seconds,
            "razon": found.reason,
        }
    return t_max, record


# --- the calibration ----------------------------------------------------------------------


def _rules(reglas: nucleo.Reglas | None) -> dict[str, object] | None:
    if reglas is None:
        return None
    return {
        "con": dict(reglas.con),
        "sin_reglas": reglas.sin_reglas,
        "valor_sin_reglas": _text(reglas.valor),
    }


def _channel(canal: grabador.Canal | None) -> dict[str, object] | None:
    if canal is None:
        return None
    return {
        "niveles": canal.depth,
        "cobertura": str(Fraction(canal.intervalos, canal.rejilla.intervalos)),
        "por_dia": {
            day.isoformat(): str(Fraction(canal.por_dia.get(day, 0), slots))
            for day, slots in canal.rejilla.por_dia.items()
        },
        "dias_por_debajo_del_80": [day.isoformat() for day in canal.dias_bajos],
    }


def _interruption(found: cintas.Interrupcion) -> dict[str, object]:
    start = VENTANAS[desarrollo.SOURCE].inicio
    return {
        "desde": (start + found.racha.desde * MINUTE).isoformat(),
        "hasta": (start + found.racha.hasta * MINUTE).isoformat(),
        "minutos": found.racha.minutos,
        "motivos": list(found.motivos),
    }


def _matrix(result: nucleo.Resultado) -> list[dict[str, object]]:
    return [
        {
            "parametro": m.parameter,
            "fuente": m.source,
            "horizonte": m.horizon,
            "poblacion": m.coverage.population,
            "muestras": m.coverage.samples,
            "cobertura": _text(m.coverage.ratio),
            "suficiente": m.coverage.enough,
            "valor": _text(m.value),
            "valor_redondeado": None if m.value is None else str(round_up_6(m.value)),
            "razon": m.reason,
            "reglas": _rules(m.reglas),
        }
        for m in result.medidas
    ]


def calibrate(e: Entradas, inner: Reader = read_minutes) -> Salida:
    """Everything, in memory. Raises ``FueraDeVentana`` or ``EntradaNoValida`` on a bad input."""
    if not VERSION.fullmatch(e.version):
        raise EntradaNoValida(f"una versión es v1, v2…: {e.version!r}")
    for name, commit in (("commit", e.commit), ("commit de la extracción", e.commit_extraccion)):
        if not COMMIT.fullmatch(commit):
            raise EntradaNoValida(f"{name}: 40 caracteres hexadecimales, no {commit!r}")
    if not SHA256.fullmatch(e.codigo):
        raise EntradaNoValida(f"identidad del código: 64 caracteres hexadecimales, no {e.codigo!r}")
    lector = Lector()
    requests: list[desarrollo.Request] = []
    inner = desarrollo.recording(inner, requests)  # the days read, for the record (F4E4-15)
    extraction = extraction_files(e.extraccion)
    members = universe(e.extraccion)
    captured = comisiones.instruments(e.captura, set(members))
    meta = metadata(e.extraccion, captured, members)
    evidence = {key: evidence_of(key, meta.opened) for key in members}
    dm = e.repositorio / DM
    limits = parse_dm_limits(dm.read_text("utf-8"))
    capital = Fraction(limits.initial_capital_usdt)
    cinta = cintas.leer(e.cinta)
    # T_max first: the engine reads only the development, and holds nothing afterwards
    t_max, t_max_record = horizons(e, lector, inner)

    recorded = grabador.load_candles(e.extraccion, lector, evidence, set(members))
    chosen = {k: v for k, v in grabador.channels(e.extraccion).items() if k in set(members)}
    costs = grabador.book_costs(e.extraccion, lector, chosen, meta.observations, capital)

    # the reference of the tape is read always, whether the universe has it or not (§6.11.13)
    reference = ("FUTURES", cintas.REFERENCIA)
    development = {
        reference: desarrollo.series(
            e.historico, *reference, evidence_of(reference, meta.opened), lector, inner
        )
    }
    interruptions = cintas.interrupciones(development[reference])

    development_end = VENTANAS[desarrollo.SOURCE].fin
    results = []
    rows: list[dict[str, object]] = []
    for key in members:
        market, symbol = key
        rec = recorded[key]
        opened = meta.opened.get(key)
        applies = not (market == "FUTURES" and opened is not None and opened >= development_end)
        dev = None
        dev_contradictions = None
        tape = None
        if applies:
            serie = development.get(key) or desarrollo.series(
                e.historico, market, symbol, evidence[key], lector, inner
            )
            datos: Sequence[Dato] = serie.candles
            if market == "FUTURES":
                accredited = cintas.acreditar(symbol, serie, cinta, interruptions)
                datos, tape = serie.con_silencios(accredited.silencios), accredited.cifras
            dev = nucleo.Fuente(datos, serie.excluded)
            dev_contradictions = serie.contradictions
        own_costs = costs.get(key, [])
        result = nucleo.measure(
            nucleo.Entrada(
                market,
                symbol,
                nucleo.Fuente(rec.datos, rec.excluded),
                dev,
                rec.marks if market == "FUTURES" else (),
                own_costs,
            )
        )
        results.append(result)
        rows.append(
            {
                "mercado": market,
                "simbolo": symbol,
                "dentro": result.inside,
                "por_que_fuera": result.why_outside,
                "apertura": _iso(opened),
                "desarrollo_aplicable": applies,
                "canal": _channel(chosen.get(key)),
                "cinta": tape,
                "libros": {
                    "muestras": len(own_costs),
                    "censurados": sum(1 for c in own_costs if c.cost is CENSURADA),
                },
                "contradicciones": {
                    "grabador": rec.contradictions,
                    "desarrollo": dev_contradictions,
                },
                "g_tau": {str(t): _text(v) for t, v in sorted(result.g_tau.items())},
                "medidas": _matrix(result),
            }
        )

    inside = [r for r in results if r.inside]
    spot = sorted(r.symbol for r in inside if r.market == "SPOT")
    table = comisiones.spot_fee_table(e.captura, spot)
    totals = nucleo.global_values(inside)
    maps = nucleo.rounded(results)

    params = None
    conjunto = None
    huella = None
    if totals is not None:
        params = RiskParameters(
            version=e.version,
            s_min=maps["s_min"],
            kappa=maps["kappa"],
            k_atr=maps["k_atr"],
            b_d={s: SideValues(long=v["long"], short=v["short"]) for s, v in maps["b_d"].items()},  # type: ignore[index, attr-defined]
            g_1m=maps["g_1m"],
            g_tau=tuple(GTauPoint(tau_seconds=t, g=g) for t, g in totals.g_tau),
            g_val=totals.g_val,
            g_cont=totals.g_cont,
            t_max_seconds=t_max,
            spot_fee_table=table,
            **CONVENTIONS,  # type: ignore[arg-type]
        )
        conjunto = canonicalize(params.model_dump())
        huella = params.fingerprint()
        if RiskParameters.model_validate_json(conjunto).fingerprint() != huella:
            raise AssertionError("the set does not round-trip through its canonical JSON")

    registro: dict[str, object] = {
        "formato": FORMAT,
        "version": e.version,
        "ventanas": {
            name: {"inicio": w.inicio.isoformat(), "fin": w.fin.isoformat()}
            for name, w in sorted(VENTANAS.items())
        },
        "corte": CORTE.isoformat(),
        "extraccion": {"commit": e.commit_extraccion, "archivos": extraction},
        "captura": capture_record(e.captura),
        "historico": history_files(e.historico, requests),
        "cinta": {"sha256": cinta.sha256, "cabecera": dict(cinta.cabecera)},
        "limites": {
            "archivo": DM.as_posix(),
            "sha256": sha256(dm),
            "huella": limits.fingerprint(),
            "initial_capital_usdt": str(limits.initial_capital_usdt),
        },
        "t_max": {"commit_motor": e.commit, "familias": t_max_record},
        "commit_herramienta": e.commit,
        "lector": lector.registro(),
        "conjunto": None
        if huella is None
        else {"archivo": (SETS / f"parametros_{e.version}.json").as_posix(), "huella": huella},
    }
    cifras: dict[str, object] = {
        "formato": FORMAT,
        "version": e.version,
        "instrumentos": rows,
        "interrupciones": [_interruption(i) for i in interruptions],
        "dentro": [f"{r.market} {r.symbol}" for r in inside],
        "globales": None
        if totals is None
        else {
            "g_tau": {str(t): str(g) for t, g in totals.g_tau},
            "g_val": str(totals.g_val),
            "g_cont": str(totals.g_cont),
            "convenciones": {k: str(v) for k, v in CONVENTIONS.items()},
        },
        "t_max": t_max_record,
        "conjunto": huella,
    }
    return Salida(e.version, conjunto, huella, registro, cifras, params)


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def write(out: Salida, root: Path) -> list[Path]:
    """The set (if there is one), its record and its figures; never over an existing file."""
    targets: list[tuple[Path, bytes]] = []
    if out.conjunto is not None:
        targets.append((root / SETS / f"parametros_{out.version}.json", out.conjunto))
    targets.append((root / RECORDS / f"registro_{out.version}.json", _json(out.registro)))
    targets.append((root / RECORDS / f"cifras_{out.version}.json", _json(out.cifras)))
    existing = [p for p, _ in targets if p.exists()]
    if existing:
        raise EntradaNoValida(f"ya existen, y una versión se escribe una sola vez: {existing}")
    for path, data in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(data)
    return [p for p, _ in targets]


def run(e: Entradas, root: Path, inner: Reader = read_minutes) -> tuple[Salida, list[Path]]:
    """Compute everything, then write it under ``root``: an error writes nothing."""
    out = calibrate(e, inner)
    return out, write(out, root)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="La calibración del riesgo de F4-E4")
    parser.add_argument("--version", required=True)
    parser.add_argument("--extraccion", type=Path, required=True)
    parser.add_argument("--captura", type=Path, required=True)
    parser.add_argument("--historico", type=Path, required=True)
    parser.add_argument("--cinta", type=Path, required=True)
    parser.add_argument("--commit-extraccion", required=True)
    parser.add_argument("--repositorio", type=Path, default=Path())
    arguments = parser.parse_args(argv)
    try:
        commit = repository_commit(arguments.repositorio)
        codigo = code_identity(arguments.repositorio, commit)
    except NoVersion as error:
        print(f"sin versión no hay calibración: {error}", file=sys.stderr)
        return 2
    entradas = Entradas(
        arguments.version,
        arguments.extraccion,
        arguments.captura,
        arguments.historico,
        arguments.cinta,
        arguments.repositorio,
        commit,
        codigo,
        arguments.commit_extraccion,
    )
    try:
        out, written = run(entradas, arguments.repositorio)
    except (
        FueraDeVentana,
        EntradaNoValida,
        comisiones.CapturaNoValida,
        cintas.CintaNoValida,
    ) as error:
        print(f"la calibración se detiene sin escribir nada: {error}", file=sys.stderr)
        return 4
    for path in written:
        print(path.as_posix())
    if out.conjunto is None:
        print("ningún instrumento tiene todas sus coberturas: no hay conjunto", file=sys.stderr)
        return 3
    print(f"huella del conjunto {out.version}: {out.huella}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
