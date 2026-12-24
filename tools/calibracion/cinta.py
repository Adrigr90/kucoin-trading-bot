"""The public trade tape of KuCoin Futures, which tells a minute without trades from a lost one
(``02`` §6.11.13, rule B). Pure but for ``leer``: no network, no clock.

* **The summary says only what the tape says** (F4E4-24): per contract and day, in which
  minutes there was some trade, or why nobody knows. It carries nothing of the candles.
* **What it accredits is decided in each calibration,** against the history being calibrated:
  a minute ``ausente`` had no trades if the tape of its day agrees with the candles, has none
  in it, and its run of minutes without a candle is not a doubtful one.
* **A doubtful run is left out whole** (F4E4-23): too long, or near an interruption common to
  the contracts, which is what the reference cannot rule out.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

from kbot.history.coverage import Presence
from tools.calibracion.desarrollo import SOURCE, Serie
from tools.calibracion.lector import VENTANAS

FORMATO: Final = "kbot cinta de operaciones de Futures 1"
BASE: Final = "https://historical-data.kucoin.com/data/futures/daily/trades"
#: The contract whose runs tell the common interruptions, and its name in the tape.
REFERENCIA: Final = "XBTUSDTM"
NOMBRES: Final = {REFERENCIA: "BTCUSDTM"}

DIA: Final = 1440  # minutes
DAY: Final = timedelta(days=1)
#: Minutes [R]: a longer run of the reference is an interruption; what it reaches on each side;
#: and a longer run of any contract is doubtful by itself.
INTERRUPCION: Final = 5
MARGEN: Final = 60
RACHA: Final = 60
#: With more than this part of its days, or of its minutes, against it, the rule is not applied.
LIMITE: Final = Fraction(1, 100)

#: Why a day has no map.
CAUSAS: Final = ("sin_archivo", "sin_suma", "suma_distinta", "fila_ilegible", "de_otro_dia")
MD5: Final = re.compile(r"[0-9a-f]{32}")
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_MAPA: Final = re.compile(rf"[0-9a-f]{{{DIA // 4}}}")
_CABECERA: Final = {"formato", "ventana", "contratos", "descarga", "commit", "dias"}
_DIA: Final = {"url", "bytes", "md5_publicado", "md5", "operaciones", "mapa", "causa"}


class CintaNoValida(Exception):
    """A summary that does not say what it should: it accredits nothing, and the tool stops."""


# --- the summary --------------------------------------------------------------------------


def direccion(contrato: str, dia: date) -> str:
    name = NOMBRES.get(contrato, contrato)
    return f"{BASE}/{name}/{name}-trades-{dia.isoformat()}.zip"


def mapa(minutos: Iterable[int]) -> str:
    """The marks of the minutes of a day with some trade, the first one the highest bit."""
    bits = 0
    for minuto in minutos:
        if not 0 <= minuto < DIA:
            raise ValueError(f"not a minute of a day: {minuto}")
        bits |= 1 << (DIA - 1 - minuto)
    return f"{bits:0{DIA // 4}x}"


def marcas(texto: str) -> list[bool]:
    return [mark == "1" for mark in f"{int(texto, 16):0{DIA}b}"]


@dataclass(frozen=True)
class Dia:
    """The tape of a contract and day: the minutes with some trade, or why nobody knows."""

    marcas: list[bool] | None
    causa: str | None


@dataclass(frozen=True)
class Cinta:
    sha256: str
    cabecera: Mapping[str, Any]
    dias: Mapping[str, Mapping[date, Dia]]


def _con_su_archivo(entry: Mapping[str, Any]) -> bool:
    """Whether the size and the two sums are those that the download leaves with that outcome
    (F4E4-28). Without a file, none. With one, its size, its own sum, and the published one:
    missing, another or the same. Only a file that did not read may be empty."""
    size, own, published = entry["bytes"], entry["md5"], entry["md5_publicado"]
    causa = entry["causa"]
    if causa == "sin_archivo":
        return size is None and own is None and published is None
    least = 1 if causa in (None, "de_otro_dia") else 0
    if type(size) is not int or size < least or own is None:
        return False
    if causa == "sin_suma":
        return published is None
    if causa == "suma_distinta":
        return published is not None and published != own
    return bool(published == own)


def _dia(contrato: str, dia: date, entry: Any) -> Dia:
    where = f"{contrato} {dia.isoformat()}"
    if not isinstance(entry, dict) or set(entry) != _DIA:
        raise CintaNoValida(f"{where}: sin sus campos")
    if entry["url"] != direccion(contrato, dia):
        raise CintaNoValida(f"{where}: es de otra dirección: {entry['url']}")
    causa, text, trades = entry["causa"], entry["mapa"], entry["operaciones"]
    for digest in (entry["md5_publicado"], entry["md5"]):
        if digest is not None and not (isinstance(digest, str) and MD5.fullmatch(digest)):
            raise CintaNoValida(f"{where}: no es una suma MD5: {digest!r}")
    if causa is not None and (causa not in CAUSAS or text is not None or trades is not None):
        raise CintaNoValida(f"{where}: una causa desconocida, o con su mapa: {causa!r}")
    if not _con_su_archivo(entry):
        raise CintaNoValida(f"{where}: un tamaño o unas sumas que no son de {causa or 'un mapa'}")
    if causa is not None:
        return Dia(None, causa)
    if not isinstance(text, str) or not _MAPA.fullmatch(text) or type(trades) is not int:
        raise CintaNoValida(f"{where}: un mapa sin su forma")
    found = marcas(text)
    if not (sum(found) <= trades and bool(trades) == any(found)):
        raise CintaNoValida(f"{where}: {sum(found)} minutos con {trades} operaciones")
    return Dia(found, None)


def leer(path: Path) -> Cinta:
    """The summary, checked whole: its format, its window, and that each day is of its contract
    and of its date. Anything else is refused (F4E4-24)."""
    body = path.read_bytes()
    try:
        data = json.loads(body)
        if not isinstance(data, dict) or data.get("formato") != FORMATO:
            raise CintaNoValida(f"no es un resumen de formato «{FORMATO}»")
        if set(data) != _CABECERA:
            raise CintaNoValida("una cabecera sin sus campos")
        window = VENTANAS[SOURCE]
        if data["ventana"] != {"inicio": window.inicio.isoformat(), "fin": window.fin.isoformat()}:
            raise CintaNoValida(f"es de otra ventana: {data['ventana']}")
        if not _COMMIT.fullmatch(data["commit"]):
            raise CintaNoValida(f"sin el commit que lo hizo: {data['commit']!r}")
        if datetime.fromisoformat(data["descarga"]).tzinfo is None:
            raise CintaNoValida("la hora de la descarga no tiene zona")
        contracts, days = data["contratos"], data["dias"]
        if contracts != sorted(set(contracts)) or sorted(days) != contracts:
            raise CintaNoValida("sus contratos no son los de sus días")
        out: dict[str, dict[date, Dia]] = {}
        for contrato in contracts:
            of_it = out.setdefault(contrato, {})
            for text, entry in days[contrato].items():
                dia = date.fromisoformat(text)
                opening = datetime.combine(dia, time(), UTC)
                if text != dia.isoformat() or not (
                    window.inicio <= opening and opening + DAY <= window.fin
                ):
                    raise CintaNoValida(f"{contrato}: {text} no es un día entero de la ventana")
                of_it[dia] = _dia(contrato, dia, entry)
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        raise CintaNoValida(f"un resumen sin su forma: {error!r}") from error
    header = {name: data[name] for name in sorted(_CABECERA - {"dias"})}
    return Cinta(hashlib.sha256(body).hexdigest(), header, out)


# --- the runs of minutes without a candle ----------------------------------------------------


@dataclass(frozen=True)
class Racha:
    """Consecutive minutes without a candle, by their place in the window; both ends count."""

    desde: int
    hasta: int

    @property
    def minutos(self) -> int:
        return self.hasta - self.desde + 1


def sin_vela(serie: Serie) -> list[bool]:
    """The minutes of the population without a candle, whatever their state."""
    return [
        candle is None and not out
        for candle, out in zip(serie.candles, serie.excluded, strict=True)
    ]


def rachas(marks: Sequence[bool]) -> list[Racha]:
    out: list[Racha] = []
    start: int | None = None
    for i, mark in enumerate((*marks, False)):
        if mark and start is None:
            start = i
        elif not mark and start is not None:
            out.append(Racha(start, i - 1))
            start = None
    return out


@dataclass(frozen=True)
class Interrupcion:
    racha: Racha
    motivos: tuple[str, ...]


def interrupciones(reference: Serie) -> list[Interrupcion]:
    """The runs of the reference that may be a failure common to the contracts: a long one, one
    with a minute that KuCoin did not say to be absent, or one at an end of the window, whose
    length nobody knows."""
    if any(reference.excluded):
        raise CintaNoValida(f"{REFERENCIA} tiene minutos no_elegible: no sirve de referencia")
    out = []
    last = len(reference.candles) - 1
    for run in rachas(sin_vela(reference)):
        states = reference.states[run.desde : run.hasta + 1]
        reasons = (
            ("mas_de_5_minutos", run.minutos > INTERRUPCION),
            ("estado_no_ausente", any(state is not Presence.AUSENTE for state in states)),
            ("borde_de_la_ventana", run.desde == 0 or run.hasta == last),
        )
        if any(holds for _, holds in reasons):
            out.append(Interrupcion(run, tuple(name for name, holds in reasons if holds)))
    return out


# --- what the tape accredits -----------------------------------------------------------------


@dataclass(frozen=True)
class Acreditacion:
    silencios: list[bool]  # each minute of the window: accredited as one without trades
    aplica: bool  # or its days or its minutes are too often against it
    cifras: dict[str, object]


def _causa(dia: Dia | None, traded: Sequence[bool]) -> str | None:
    """Why the tape of a day does not serve against these candles, or ``None`` if it does."""
    if dia is None:
        return "no_esta_en_el_resumen"
    if dia.marcas is None:
        return dia.causa
    if any(candle and not trade for candle, trade in zip(traded, dia.marcas, strict=True)):
        return "vela_sin_operaciones"
    return None


def acreditar(
    contrato: str, serie: Serie, cinta: Cinta, comunes: Sequence[Interrupcion]
) -> Acreditacion:
    """The minutes ``ausente`` of a contract that had no trades (rule B), and its figures."""
    size = len(serie.candles)
    without = sin_vela(serie)
    absent = [
        gone and state is Presence.AUSENTE
        for gone, state in zip(without, serie.states, strict=True)
    ]
    long_run, near = [False] * size, [False] * size
    zones = [(i.racha.desde - MARGEN, i.racha.hasta + MARGEN) for i in comunes]
    for run in rachas(without):
        span = slice(run.desde, run.hasta + 1)
        if run.minutos > RACHA:
            long_run[span] = [True] * run.minutos
        if any(run.desde <= end and first <= run.hasta for first, end in zones):
            near[span] = [True] * run.minutos
    silent = [False] * size
    bad: Counter[str] = Counter()
    days = traded = in_bad_day = 0
    first_day = VENTANAS[SOURCE].inicio.date()
    for n, start in enumerate(range(0, size, DIA)):
        here = [i for i in range(start, min(start + DIA, size)) if absent[i]]
        if not here:
            continue
        days += 1
        dia = cinta.dias.get(contrato, {}).get(first_day + n * DAY)
        cause = _causa(dia, serie.traded[start : start + DIA])
        if cause is not None:
            bad[cause] += 1
            in_bad_day += len(here)
        for i in here:
            some = dia is not None and dia.marcas is not None and dia.marcas[i - start]
            traded += some
            silent[i] = not (some or cause is not None or long_run[i] or near[i])
    total = sum(absent)
    against = {
        "dias_no_validos": bad.total() > LIMITE * days,
        "ausentes_con_operaciones": traded > LIMITE * total,
    }
    applies = not any(against.values())
    accredited = silent if applies else [False] * size
    return Acreditacion(
        accredited,
        applies,
        {
            "aplica": applies,
            "por_que_no": [name for name, holds in against.items() if holds],
            "dias_con_ausente": days,
            "dias_validos": days - bad.total(),
            "dias_no_validos": dict(sorted(bad.items())),
            "ausentes": total,
            "acreditados": sum(accredited),
            "con_operaciones": traded,
            "en_dia_no_valido": in_bad_day,
            "en_racha_larga": sum(a and b for a, b in zip(absent, long_run, strict=True)),
            "cerca_de_interrupcion": sum(a and b for a, b in zip(absent, near, strict=True)),
            "racha_acreditada_mas_larga": max((r.minutos for r in rachas(accredited)), default=0),
        },
    )
