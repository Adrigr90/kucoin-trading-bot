"""The only reader of the sealed history (``02`` §12.9.3).

    python -m kbot.sombra.calienta baja --historia DIR --capturas DIR
    python -m kbot.sombra.calienta decide --historia DIR --capturas DIR --salida DIR

``baja`` asks Kraken, once, for the daily candles of every contract of the classes, from their
beginning to the day before, and keeps them in a folder that nobody else can open. What is of the
start or later is never asked for: that comes from the captures. ``decide`` has no network: with
that folder and the daily tomas it says what the portfolio wants each day.

**Nothing else comes out of here:** of each day the weights of A, and of each week the contracts of
C, by their name, and the two sizes (``decisiones``). Not a price, nor a return, nor an order of
one contract before another; neither in what it writes, nor when it fails: an error says which
contract and which kind of failure, and never what there was in it.

**What is decided for a day is always the same:** it comes out of the history and of the tomas up to
that day, and of nothing that came later. So a day that was missed can be decided afterwards."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import math
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from datetime import time as hora
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import httpx
import structlog

from kbot.core.clock import to_rfc3339
from kbot.sombra import captura, congelado
from kbot.sombra.captura import LIBRE, PERPETUO, una_sola
from kbot.sombra.decisiones import (
    FUENTE,
    Decisiones,
    Lectura,
    NoSonDecisiones,
    Semana,
    escribe,
    lee,
)
from kbot.sombra.reglas import CARTERA, es_de_la_cartera, se_puede_abrir
from kbot.sombra.senales import Dia, Panel
from kbot.sombra.toma import (
    CADA_HORA,
    DIARIA,
    VENTA,
    NoEsUnaToma,
    Toma,
    Vela,
    buena,
    dias_de,
    numero,
    por_nombre,
    tomas,
    velas_de,
)
from kbot.titulares.graba import anota, guarda
from kbot.upload.durable import REAL, FileOps, read_json, write_json

log = structlog.get_logger("kbot.sombra.calienta")

RESERVA: Final = "reserva.json"
HISTORIA: Final = "historia.jsonl.gz"
INICIADA: Final = "iniciada"
COMPLETADA: Final = "completada"
FALLIDA: Final = "fallida"
FORMATO: Final = 1
EMPIEZA: Final = datetime(2022, 1, 1, tzinfo=UTC)  # before the first of these contracts
DIA: Final = timedelta(days=1)
PLAZO: Final = 600.0  # seconds of all the questions
DURA: Final = timedelta(seconds=PLAZO + 60)  # the whole download
ACABA: Final[date] = CARTERA.revisiones[-1]  # from that day on, nothing is decided
# When the tomas of a day begin, and when they have ended, with a minute for what is not asking.
# The download has their turn, and one that found it taken would be lost.
TOMAS: Final = tuple(
    (empieza, empieza + timedelta(seconds=captura.PLAZO[clase] + 60))
    for clase, empieza in (
        *(("horaria", timedelta(hours=h) + CADA_HORA) for h in range(24)),
        ("horaria", VENTA),
        ("diaria", DIARIA),
    )
)


class NoSeLee(Exception):
    """Something is not as it has to be. Its words never say what there was in the history."""


def a_las_cero(dia: date) -> datetime:
    return datetime.combine(dia, hora(), UTC)


@contextmanager
def _a_solas(*carpetas: Path) -> Iterator[None]:
    """With the turn of all of them, or ``NoSeLee``."""
    with ExitStack() as suyos:
        for carpeta in carpetas:
            try:
                suyos.enter_context(una_sola(carpeta))
            except OSError as error:
                raise NoSeLee(f"{carpeta.name}: {error}") from None
        yield


# The reservation (§12.5.1): what says that there is a history, and whether it may be asked for.


def reserva(historia: Path) -> Mapping[str, Any]:
    """What it says, or nothing if there is none yet."""
    try:
        dicho = read_json(historia / RESERVA)
    except FileNotFoundError:
        if (historia / HISTORIA).exists():
            raise NoSeLee("hay una historia sin su reserva") from None
        return {}
    except (OSError, ValueError) as error:
        raise NoSeLee(f"la reserva no se lee: {type(error).__name__}") from None
    if not isinstance(dicho, dict) or dicho.get("estado") not in {INICIADA, COMPLETADA, FALLIDA}:
        raise NoSeLee("la reserva no se entiende")
    return dicho


# The download.


def cabe(ahora: datetime) -> bool:
    """No toma is at work, nor is any due while a whole download would last."""
    acaba = ahora + DURA
    return not any(
        cero + empieza <= acaba and ahora <= cero + fin
        for cero in (a_las_cero(ahora.date()), a_las_cero(ahora.date() + DIA))
        for empieza, fin in TOMAS
    )


async def _dice(toma: captura.Toma, que: str, url: str) -> Mapping[str, Any]:
    """A good answer, as ``toma`` reads those of the captures; or the kind of failure."""
    toma.lineas.clear()  # nothing of what is asked here is kept as it came
    try:
        await toma.pide(url)
    except captura.Basta as porque:
        raise NoSeLee(f"{que}: {porque}") from None
    linea = json.loads(toma.lineas[-1])
    dicho = buena(linea)
    if dicho is None:
        raise NoSeLee(f"{que}: {linea.get('fallo') or linea.get('codigo')}")
    return dict(dicho)


async def _todas_las_de(toma: captura.Toma, contrato: str, fin: date) -> dict[date, Vela]:
    """The candles of a contract before a day, from its first one, page after page."""
    velas, desde, hasta = dict[date, Vela](), EMPIEZA, a_las_cero(fin) - timedelta(seconds=1)
    while desde < hasta:
        dicho = await _dice(
            toma, contrato, f"{captura.FUTUROS}/api/charts/v1/trade/{contrato}/1d"
            f"?from={int(desde.timestamp())}&to={int(hasta.timestamp())}",
        )  # fmt: skip
        mas = dicho.get("more_candles")
        if not isinstance(dicho.get("candles"), list) or not isinstance(mas, bool):
            raise NoSeLee(f"{contrato}: no son velas")
        velas |= {dia: v for dia, v in dias_de(dicho).items() if desde.date() <= dia < fin}
        if not mas:
            break
        ultima = max((cuando for cuando, _ in velas_de(dicho)), default=desde - DIA)
        if ultima < desde:
            raise NoSeLee(f"{contrato}: no avanza")
        desde = a_las_cero(ultima.date() + DIA)
    return velas


async def _pide(toma: captura.Toma, fin: date) -> dict[str, dict[date, Vela]]:
    """Of every perpetual of the classes, whatever state it is in."""
    dicho = await _dice(toma, "instruments", f"{captura.FUTUROS}/derivatives/api/v3/instruments")
    contratos = sorted(
        s
        for s, x in por_nombre(dicho, "instruments").items()
        if PERPETUO.fullmatch(s) and es_de_la_cartera(x)
    )
    if not contratos:
        raise NoSeLee("instruments: ningún contrato de la cartera")
    return {s: await _todas_las_de(toma, s, fin) for s in contratos}


def _como_las_capturas(todas: Mapping[str, Mapping[date, Vela]], capturas: Path, fin: date) -> None:
    """It is not going to be asked for again. So, before it is called complete: of every contract,
    each day that the daily tomas have is there too."""
    hubo = False
    for toma in tomas(capturas, ("diaria",)):
        for contrato in sorted(toma.dias.keys() & todas.keys()):
            hubo = True
            if any(dia < fin and dia not in todas[contrato] for dia in toma.dias[contrato]):
                raise NoSeLee(f"{contrato}: faltan días que tiene la captura")
    if not hubo:
        raise NoSeLee("no hay ninguna toma diaria con que compararla")


def _en_bytes(todas: Mapping[str, Mapping[date, Vela]]) -> bytes:
    """A line for each contract, with the numbers as Kraken wrote them."""
    lineas: list[Any] = [{"historia": FORMATO, "contratos": len(todas)}]
    for contrato, velas in sorted(todas.items()):
        suyas = [
            [dia.isoformat(), str(v.abre), str(v.cierra), str(v.volumen)]
            for dia, v in sorted(velas.items())
        ]
        lineas.append({"contrato": contrato, "velas": suyas})
    return gzip.compress(b"".join((json.dumps(x) + "\n").encode() for x in lineas), mtime=0)


async def baja(
    historia: Path,
    capturas: Path,
    version: congelado.Congelado,
    cliente: httpx.AsyncClient,
    *,
    ahora: Callable[[], datetime] = lambda: datetime.now(UTC),
    mono: Callable[[], float] = time.monotonic,
    duerme: Callable[[float], Awaitable[None]] = asyncio.sleep,
    libre: Callable[[Path], int] = lambda ruta: shutil.disk_usage(ruta).free,
    ops: FileOps = REAL,
) -> Mapping[str, Any]:
    """The history, once. Returns its reservation. A try that did not end can be made again: nothing
    has come out of it, and nothing of it is kept."""
    while not cabe(ahora()):
        await duerme(10.0)
    with _a_solas(historia, capturas):
        antes = reserva(historia)
        if antes.get("estado") == COMPLETADA:
            raise NoSeLee("la historia ya está bajada: no se baja otra")
        if libre(historia) < LIBRE:
            raise NoSeLee("el disco está casi lleno")
        empezada = ahora()
        fin = min(empezada.date(), version.arranque)
        dice = {
            "formato": FORMATO, "version": version.etiqueta,
            "intento": antes.get("intento", 0) + 1, "empezada": to_rfc3339(empezada),
        }  # fmt: skip
        write_json(historia / RESERVA, dice | {"estado": INICIADA}, ops)
        temporal = historia / f".{HISTORIA}.tmp"
        try:
            toma = captura.Toma(cliente, PLAZO, ahora, mono, duerme)
            todas = await _pide(toma, fin)
            _como_las_capturas(todas, capturas, fin)
            primero = min(min(velas) for velas in todas.values() if velas)
            cuerpo = _en_bytes(todas)
            ops.write(temporal, cuerpo)
            ops.fsync_file(temporal)
            ops.rename(temporal, historia / HISTORIA)
            ops.fsync_directory(historia)
        except Exception as error:
            for suyo in (temporal, historia / HISTORIA):
                with suppress(OSError):
                    suyo.unlink(missing_ok=True)
            fallo = str(error) if isinstance(error, NoSeLee) else type(error).__name__
            acabada = {"acabada": to_rfc3339(ahora()), "estado": FALLIDA, "fallo": fallo}
            write_json(historia / RESERVA, dice | acabada, ops)
            raise NoSeLee(fallo) from None
        dice |= {
            "acabada": to_rfc3339(ahora()), "estado": COMPLETADA,
            "desde": primero.isoformat(), "hasta": (fin - DIA).isoformat(),
            "contratos": len(todas),
            "sha256": hashlib.sha256(cuerpo).hexdigest(),
        }  # fmt: skip
        write_json(historia / RESERVA, dice, ops)
    return dice


# What is known for each day.


def _dia(v: Vela) -> Dia | None:
    abre, cierra, volumen = float(v.abre), float(v.cierra), float(v.volumen)
    bien = 0 < abre < math.inf and 0 < cierra < math.inf and volumen < math.inf
    return Dia(abre, cierra, volumen) if bien else None


class Pasado:
    """The history, and what each daily toma adds to it. Of each candle, what the first one that
    brought it said: nothing that came later changes what was decided."""

    def __init__(self, hasta: date, velas: dict[str, dict[date, Dia]]):
        self.hasta, self.velas = hasta, velas  # the last day of the history
        self.primero = min(dia for suyas in velas.values() for dia in suyas)
        self.tomas: list[tuple[date, frozenset[str]]] = []  # who could be opened in each

    def mira(self, toma: Toma) -> None:
        de = toma.de.date()
        for contrato, suyas in toma.dias.items():
            tiene = self.velas.setdefault(contrato, {})
            for dia, vela in suyas.items():
                if self.hasta < dia < de and dia not in tiene and (x := _dia(vela)) is not None:
                    tiene[dia] = x
        abiertos = (s for s, x in toma.instruments.items() if se_puede_abrir(x))
        self.tomas.append((de, frozenset(abiertos)))

    def permitidos(self, dia: date) -> frozenset[str]:
        """Those of the toma of that day, or of the next one that there is; before the first one,
        its own."""
        return next(quienes for de, quienes in self.tomas if de >= dia)

    def panel(self, dia: date) -> Panel:
        """What was known at 00:00 of a day. Who has never been allowed is in no list."""
        todos = frozenset[str]().union(*(quienes for _, quienes in self.tomas))
        velas = {s: suyas for s, suyas in self.velas.items() if s in todos}
        return Panel(self.primero, (dia - self.primero).days, velas, self.permitidos)


def _cifra(x: float) -> Decimal:
    return Decimal(repr(x))


def decide(
    pasado: Pasado, diarias: Iterable[Toma], arranque: date, ya: Decisiones | None = None
) -> Decisiones:
    """What the portfolio wants for each day that has its toma, from the start to the end; of a
    week, with the first one that it has. Without ``instruments``, one is as if it had not come."""
    ya = Decisiones() if ya is None else ya
    dias = dict[date, tuple[str, Mapping[str, Decimal]]]()
    semanas = dict[date, Semana]()
    for toma in diarias:
        if not toma.instruments:
            continue
        pasado.mira(toma)
        dia = toma.de.date()
        lunes = dia - dia.weekday() * DIA
        if not arranque <= dia < ACABA:
            continue
        hoy = pasado.panel(dia)
        if lunes not in semanas and lunes not in ya.semanas:
            x = (hoy if dia == lunes else pasado.panel(lunes)).de_la_semana()
            # By their names: in the order of the panel, they would say who moves the most.
            semanas[lunes] = Semana(
                toma.huella, tuple(sorted(x.compra)), tuple(sorted(x.vende)), _cifra(x.ka),
                _cifra(x.kc),
            )  # fmt: skip
        if dia not in ya.dias:
            dias[dia] = (toma.huella, {s: _cifra(w) for s, w in hoy.del_dia().items() if w})
    return Decisiones(dias, semanas)


def abre(historia: Path, suya: Mapping[str, Any]) -> Pasado:
    """The history, if it is the one that its reservation says."""
    cuerpo = (historia / HISTORIA).read_bytes()
    if hashlib.sha256(cuerpo).hexdigest() != suya["sha256"]:
        raise NoSeLee("la historia no es la de su reserva")
    cabeza, *lineas = (json.loads(x) for x in gzip.decompress(cuerpo).splitlines())
    if cabeza != {"historia": FORMATO, "contratos": len(lineas)}:
        raise NoSeLee("la historia tiene otro formato")
    velas = dict[str, dict[date, Dia]]()
    for x in lineas:
        suyas = velas[x["contrato"]] = {}
        for dia, *cifras in x["velas"]:
            primera, ultima, volumen = (numero(y) for y in cifras)
            if primera is None or ultima is None or volumen is None:
                raise NoSeLee(f"{x['contrato']}: una vela que no se entiende")
            if (vela := _dia(Vela(primera, ultima, volumen))) is not None:
                suyas[date.fromisoformat(dia)] = vela
    return Pasado(date.fromisoformat(suya["hasta"]), velas)


def lectura(
    historia: Path,
    capturas: Path,
    salida: Path,
    version: congelado.Congelado,
    *,
    ahora: Callable[[], datetime] = lambda: datetime.now(UTC),
    ops: FileOps = REAL,
) -> Decisiones:
    """One reading: it is written down before it is made, and what comes out of it, after."""
    suya = reserva(historia)
    if suya.get("estado") != COMPLETADA:
        raise NoSeLee(f"no hay historia: la reserva está {suya.get('estado', 'sin hacer')}")
    with _a_solas(salida):
        cuando = ahora()
        carpeta = salida / f"{cuando:%Y-%m-%d}"
        if not carpeta.is_dir():
            carpeta.mkdir()
            ops.fsync_directory(salida)
        que = {
            "version": version.etiqueta, "empezada": to_rfc3339(cuando), "desde": suya["desde"],
            "hasta": suya["hasta"], "contratos": suya["contratos"], "huella": suya["sha256"],
            "bajada": {x: suya[x] for x in ("version", "intento", "empezada", "acabada")},
        }  # fmt: skip
        anota(carpeta, {"fuente": "lectura"} | que, ops)
        nuevas = decide(
            abre(historia, suya), tomas(capturas, ("diaria",)), version.arranque,
            lee(salida, version.etiqueta),
        )  # fmt: skip
        desde, hasta = (date.fromisoformat(suya[x]) for x in ("desde", "hasta"))
        cabeza = Lectura(
            version.etiqueta, cuando, desde, hasta, suya["contratos"], suya["sha256"]
        )  # fmt: skip
        cuerpo = escribe(cabeza, nuevas)
        anota(carpeta, {
            "fuente": FUENTE, "version": version.etiqueta, "empezada": to_rfc3339(cuando),
            "dias": len(nuevas.dias), "semanas": len(nuevas.semanas),
            "sha256": hashlib.sha256(cuerpo).hexdigest(),
            "archivo": guarda(carpeta, FUENTE, cuerpo, ops),
        }, ops)  # fmt: skip
    return nuevas


async def _baja(historia: Path, capturas: Path, version: congelado.Congelado) -> Mapping[str, Any]:
    cabeceras = {"User-Agent": captura.AGENTE, "Accept-Encoding": "identity"}
    async with httpx.AsyncClient(
        headers=cabeceras, timeout=captura.UNA, trust_env=False
    ) as cliente:
        return await baja(historia, capturas, version, cliente)


def _hace(a: argparse.Namespace) -> dict[str, int]:
    """What the log says of it: how many, and of what."""
    version = congelado.lee()
    congelado.solo_lo_congelado()
    if a.orden == "baja":
        suya = asyncio.run(_baja(a.historia, a.capturas, version))
        return {"contratos": suya["contratos"], "intento": suya["intento"]}
    nuevas = lectura(a.historia, a.capturas, a.salida, version)
    return {"dias": len(nuevas.dias), "semanas": len(nuevas.semanas)}


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.sombra.calienta")
    ordenes = opciones.add_subparsers(dest="orden", required=True)
    for orden, suyas in (
        ("baja", ("historia", "capturas")),
        ("decide", ("historia", "capturas", "salida")),
    ):
        otras = ordenes.add_parser(orden)
        for nombre in suyas:
            otras.add_argument(f"--{nombre}", type=Path, required=True)
    a = opciones.parse_args()
    try:
        hecho = _hace(a)
    except (NoSeLee, congelado.SinCongelar, NoEsUnaToma, NoSonDecisiones) as error:
        dice = str(error)  # what these say is never a figure
    except Exception as error:
        dice = type(error).__name__  # its words may have a figure of the history
    else:
        log.info("sombra.calienta", orden=a.orden, **hecho)
        return 0
    print(f"{a.orden}: {dice}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
