"""What Kraken would have charged and liquidated in the lives of a paper account (02 §7.12.4 and
§7.12.5; KS2 and KS8). By hand or once a day: it reads the base and writes only in its folder.

    python -m tools.contraste_kraken tasas CARPETA [PFXBTUSD ...]        # with network
    python -m tools.contraste_kraken medir CARPETA --cuenta N            # without network
    python -m tools.contraste_kraken informe CARPETA                     # with neither

``tasas`` keeps each answer of the public history as it came, compressed, with its SHA-256; without
contracts, those of the last days of the recorder. ``medir`` leaves a file for each life: it has to
be run within the days that the feed of a life lasts, and it ends with 1 if a life became arguable
or could not be read. The file of a life is final once nothing can change it and its rates are
published, or 48 hours after its close; until then it is ``pendiente``.

``medir`` also leaves the census, ``censo.json``: all the lives of the account at an instant, with
the reason of each one that it could not measure. The report is of the census and not of the files
that there are (F5K2-07): it concludes nothing of a census that did not end, nor of a window that
had not ended when it was taken.

In the server, two units with two identities do it each day, and the one that has network has
nothing of the account (§7.12.8).
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import os
import sys
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

import psycopg

from kbot.capa.contraste_plaza import Medida, Situacion, medir, ns, vidas
from kbot.core.instancia import INSTANCES, KRAKEN
from kbot.db.conexion import connect
from kbot.kraken.cuentas import FALTA_TASA, Juicio, Tasa
from kbot.kraken.referencia import tasas_absolutas
from kbot.kraken.rest import Rest
from kbot.kraken.traductor import lee, nombre
from kbot.procesos.configuracion import ConfiguracionInvalida, leer

VENTANA: Final = timedelta(days=30)
PLAZO: Final = timedelta(hours=48)
SIN_MEDIR_MAXIMO: Final = Fraction(1, 100)
DIFERENCIA_MAXIMA: Final = Fraction(5, 100)
RECIENTES: Final = """
SELECT DISTINCT symbol FROM market.universe_snapshots
WHERE market = 'FUTURES' AND in_universe AND evaluated_at >= now() - interval '40 days' ORDER BY 1
"""  # more than what a life lasts, with what its file waits for
CUENTA: Final = "SELECT created_at FROM trading.paper_accounts WHERE paper_account_id = %s"
GRUPOS: Final = (
    ("todas", None),
    ("acreditadas", Juicio.ACREDITADA),
    ("discutibles", Juicio.DISCUTIBLE),
    ("sin medir", Juicio.SIN_MEDIR),
)


class ContrasteError(RuntimeError):
    """What is in the folder is not what this tool left there."""


def _escribe(path: Path, text: str) -> None:
    _guarda(path, text.encode())


def _guarda(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


# --- the rates --------------------------------------------------------------------------------


def guarda_tasas(folder: Path, symbol: str, text: str, at: datetime) -> Path:
    """An answer, as it came. The name says when, and its sum is beside it."""
    path = folder / "tasas" / f"{symbol}_{at:%Y%m%dT%H%M%SZ}.json.gz"
    _escribe(path.with_suffix(".sha256"), hashlib.sha256(text.encode()).hexdigest() + "\n")
    _guarda(path, gzip.compress(text.encode(), mtime=0))
    return path


def lee_tasas(folder: Path, symbol: str) -> dict[int, Tasa]:
    """All that was kept of a contract. Two answers that do not agree in an hour are an error: one
    of them was charged."""
    found: dict[int, Tasa] = {}
    for path in sorted((folder / "tasas").glob(f"{symbol}_*.json.gz")):
        try:
            text = gzip.decompress(path.read_bytes())
        except (EOFError, OSError, zlib.error) as error:
            raise ContrasteError(f"{path.name} is not what was kept") from error
        if hashlib.sha256(text).hexdigest() != path.with_suffix(".sha256").read_text().strip():
            raise ContrasteError(f"{path.name} is not what was kept")
        for hour, (relative, absolute) in tasas_absolutas(lee(text.decode())).items():
            rate = Tasa(ns(hour), relative, absolute)
            if found.setdefault(rate.hora, rate) != rate:
                raise ContrasteError(f"{path.name}: another rate for {hour}")
    return found


async def baja(folder: Path, symbols: Sequence[str]) -> None:
    async with Rest() as rest:
        for symbol in symbols:
            given = await rest.pide("funding", params={"symbol": nombre(symbol)})
            tasas_absolutas(given.datos)  # what cannot be read is not kept
            print(guarda_tasas(folder, symbol, given.texto, given.recibida).name)


# --- a life in its file -----------------------------------------------------------------------


@dataclass(frozen=True)
class Ficha:
    """What the report needs of a life, as its file has it. An open one has no result."""

    vida: str
    simbolo: str
    familia: str
    abierta: datetime
    cerrada: datetime | None
    definitiva: bool
    juicio: Juicio
    motivos: tuple[str, ...]
    res: Decimal | None
    comisiones: Decimal
    falta: str  # why its funding is not measured, if it is not
    asentado: Fraction
    exacto: Fraction
    partes: tuple[Fraction, Fraction, Fraction]  # quantity, price and roundings
    absoluta: Fraction
    lejos: tuple[str, ...]  # each execution at more than 1 % of the best price
    sin_libro: int

    @property
    def medida(self) -> bool:
        return self.cerrada is not None and not self.falta


def definitiva(situacion: Situacion, medida: Medida, now: datetime) -> bool:
    """Whether nothing will change it. A rate that is not published yet comes in an hour or two."""
    if situacion.cerrada is None or not situacion.soltada:
        return False
    waits = FALTA_TASA in {medida.falta, *(f.motivo for f in medida.finales)}
    return not waits or now - situacion.cerrada >= PLAZO


def ficha(medida: Medida, final: bool) -> Ficha:
    hours = medida.financiacion.horas if medida.financiacion is not None else ()
    parts = (
        sum((h.cantidad for h in hours), Fraction(0)),
        sum((h.precio for h in hours), Fraction(0)),
        sum((h.redondeo for h in hours), Fraction(0)),
    )
    far = tuple(
        f"{'compra' if e.compra else 'venta'} {e.instante.isoformat()} bid {e.bid} ask {e.ask}: "
        + ", ".join(f"{n} a {price}" for price, n in e.niveles)
        for e in medida.ejecuciones
        if e.lejos
    )
    return Ficha(
        vida=medida.vida,
        simbolo=medida.simbolo,
        familia=medida.familia,
        abierta=medida.abierta,
        cerrada=medida.cerrada,
        definitiva=final,
        juicio=medida.juicio,
        motivos=tuple(sorted({f.motivo for f in medida.finales if f.motivo})),
        res=medida.res,
        comisiones=medida.comisiones,
        falta=medida.falta,
        asentado=sum((h.asentado for h in hours), Fraction(0)),
        exacto=sum((h.exacto for h in hours), Fraction(0)),
        partes=parts,
        absoluta=medida.financiacion.absoluta if medida.financiacion is not None else Fraction(0),
        lejos=far,
        sin_libro=sum(e.lejos is None for e in medida.ejecuciones),
    )


def a_json(card: Ficha, medida: Medida | None = None) -> str:
    said: dict[str, Any] = {
        "vida": card.vida,
        "simbolo": card.simbolo,
        "familia": card.familia,
        "abierta": card.abierta.isoformat(),
        "cerrada": card.cerrada and card.cerrada.isoformat(),
        "definitiva": card.definitiva,
        "juicio": card.juicio.value,
        "motivos": list(card.motivos),
        "res": None if card.res is None else str(card.res),
        "comisiones": str(card.comisiones),
        "falta": card.falta,
        "asentado": str(card.asentado),
        "exacto": str(card.exacto),
        "partes": [str(p) for p in card.partes],
        "absoluta": str(card.absoluta),
        "lejos": list(card.lejos),
        "sin_libro": card.sin_libro,
    }
    if medida is not None:  # the figures behind it, which the report does not read
        said["finales"] = [
            {
                "juicio": f.juicio.value,
                "motivo": f.motivo,
                "instantes_ns": {
                    r.name.lower(): None if at is None else str(at) for r, at in f.instantes.items()
                },
            }
            for f in medida.finales
        ]
        hours = medida.financiacion.horas if medida.financiacion is not None else ()
        said["horas"] = [
            {name: str(getattr(h, name)) for name in
             ("hora", "asentado", "exacto", "cantidad", "precio", "redondeo")}
            for h in hours
        ]  # fmt: skip
    return json.dumps(said, ensure_ascii=False, indent=1) + "\n"


def de_json(text: str) -> Ficha:
    said = json.loads(text)
    quantity, price, rounding = (Fraction(p) for p in said["partes"])
    return Ficha(
        vida=said["vida"],
        simbolo=said["simbolo"],
        familia=said["familia"],
        abierta=datetime.fromisoformat(said["abierta"]),
        cerrada=said["cerrada"] and datetime.fromisoformat(said["cerrada"]),
        definitiva=said["definitiva"],
        juicio=Juicio(said["juicio"]),
        motivos=tuple(said["motivos"]),
        res=None if said["res"] is None else Decimal(said["res"]),
        comisiones=Decimal(said["comisiones"]),
        falta=said["falta"],
        asentado=Fraction(said["asentado"]),
        exacto=Fraction(said["exacto"]),
        partes=(quantity, price, rounding),
        absoluta=Fraction(said["absoluta"]),
        lejos=tuple(said["lejos"]),
        sin_libro=said["sin_libro"],
    )


def lee_ficha(path: Path) -> Ficha:
    return de_json(path.read_text(encoding="utf-8"))


def fallida(one: Situacion, why: str, now: datetime) -> Ficha:
    """A life that could not be measured: it is of the account, and nothing is known of it. It may
    be measured yet until 48 hours after its close; from then on, it is one of those lost."""
    ended = one.cerrada is not None and one.soltada and now - one.cerrada >= PLAZO
    zero = Fraction(0)
    return Ficha(
        vida=one.vida,
        simbolo=one.simbolo,
        familia=one.familia,
        abierta=one.consumida,
        cerrada=one.cerrada,
        definitiva=ended,
        juicio=Juicio.SIN_MEDIR,
        motivos=(why,),
        res=None,
        comisiones=Decimal(0),
        falta=why,
        asentado=zero,
        exacto=zero,
        partes=(zero, zero, zero),
        absoluta=zero,
        lejos=(),
        sin_libro=0,
    )


# --- the census -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Censo:
    """All the lives that an account had at an instant. One that is not ``completo`` was begun and
    did not end: what it has is not all that there is."""

    cuenta: int
    abierta: datetime
    hecho: datetime
    completo: bool
    fichas: tuple[Ficha, ...]


def _archivo(folder: Path, name: str) -> Path:
    return folder / "vidas" / f"{name}.json"


def escribe_censo(folder: Path, censo: Censo, vidas: Mapping[str, Ficha | None]) -> None:
    """``vidas``: each life by its reservation, with its card if it could not be measured. Of the
    others, the card is in its file."""
    said = {
        "cuenta": censo.cuenta,
        "abierta": censo.abierta.isoformat(),
        "hecho": censo.hecho.isoformat(),
        "completo": censo.completo,
        "vidas": {name: card and json.loads(a_json(card)) for name, card in vidas.items()},
    }
    _escribe(folder / "censo.json", json.dumps(said, ensure_ascii=False, indent=1) + "\n")


def lee_censo(folder: Path) -> Censo:
    said = json.loads((folder / "censo.json").read_text(encoding="utf-8"))
    files = {p.stem: p for p in sorted((folder / "vidas").glob("*.json"))}
    if said["completo"]:
        lives: Mapping[str, Any] = said["vidas"]
        if unknown := files.keys() - lives.keys():
            raise ContrasteError(f"not in the census: {', '.join(sorted(unknown))}")
        if missing := {name for name, card in lives.items() if card is None} - files.keys():
            raise ContrasteError(f"without their file: {', '.join(sorted(missing))}")
        cards = [
            lee_ficha(files[name]) if card is None else de_json(json.dumps(card))
            for name, card in lives.items()
        ]
    else:
        cards = [lee_ficha(path) for path in files.values()]
    return Censo(
        cuenta=said["cuenta"],
        abierta=datetime.fromisoformat(said["abierta"]),
        hecho=datetime.fromisoformat(said["hecho"]),
        completo=said["completo"],
        fichas=tuple(cards),
    )


# --- the measure ------------------------------------------------------------------------------


def mide(
    folder: Path,
    conn: psycopg.Connection,
    account: int,
    modelo: Any,
    now: datetime,
    rates: Path | None = None,
) -> int:
    """All the lives that have no final file yet. 1 if one of them became arguable, or failed.

    Whatever interrupts it leaves a census that did not end, for it is written so before any life
    is looked for. ``now`` is from before that: what is opened later is not of the census."""
    row = conn.execute(CUENTA, (account,)).fetchone()
    if row is None:
        raise ContrasteError(f"there is no account {account}")
    if (folder / "censo.json").exists():
        said = json.loads((folder / "censo.json").read_text(encoding="utf-8"))
        if said["cuenta"] != account:
            raise ContrasteError(f"the folder is of the account {said['cuenta']}")
    censo = Censo(account, row[0], now, False, ())
    escribe_censo(folder, censo, {})
    ended = 0
    seen: dict[str, Ficha | None] = {}
    for one in vidas(conn, account):
        path = _archivo(folder, one.reserva)
        before = lee_ficha(path) if path.exists() else None
        seen[one.reserva] = None
        if before is not None and before.definitiva:
            continue
        if one.corte is None:  # nothing failed: there is nothing to replay yet
            seen[one.reserva] = fallida(one, "todavía no se puede rehacer", now)
            continue
        try:
            found = medir(conn, account, one, modelo, lee_tasas(rates or folder, one.simbolo))
        except Exception as error:  # the others are measured all the same
            conn.rollback()
            why = f"{type(error).__name__}: {error}"
            print(f"FALLO {one.reserva}: {why}", file=sys.stderr)
            seen[one.reserva] = fallida(one, f"no se pudo medir: {_linea(why)}", now)
            ended = 1
            continue
        card = ficha(found, definitiva(one, found, now))
        _escribe(path, a_json(card, found))
        if card.juicio is Juicio.DISCUTIBLE and (before is None or before.juicio != card.juicio):
            print(f"DISCUTIBLE {card.vida} ({card.simbolo}): {'; '.join(card.motivos)}")
            ended = 1
    escribe_censo(folder, replace(censo, completo=True), seen)
    return ended


def _linea(why: str) -> str:
    """A reason as a cell of a table takes it."""
    return " ".join(why.replace("|", "/").split())[:200]


# --- the report -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ventana:
    """The lives that decide about the model: those opened in the 30 days since the account was,
    or in the days that they are extended by while too many cannot be measured."""

    fin: datetime
    vidas: tuple[Ficha, ...]
    concluida: bool
    motivo: str

    @property
    def medidas(self) -> tuple[Ficha, ...]:
        return tuple(v for v in self.vidas if v.medida)

    @property
    def cambia(self) -> bool | None:
        """Whether the model is changed for the exact one; None if there is nothing to say."""
        fees = sum((Fraction(v.comisiones) for v in self.medidas), Fraction(0))
        if not self.concluida or fees <= 0:
            return None
        return sum((v.absoluta for v in self.medidas), Fraction(0)) > DIFERENCIA_MAXIMA * fees


def ventana(censo: Censo) -> Ventana:
    end, why = censo.abierta + VENTANA, "no habían pasado sus 30 días en la última medida"
    inside = tuple(c for c in censo.fichas if c.abierta < end)
    if not censo.completo:
        return Ventana(end, inside, False, "la última medida no acabó, y faltan vidas por mirar")
    while end <= censo.hecho:
        inside = tuple(c for c in censo.fichas if c.abierta < end)
        waiting = sum(not c.definitiva for c in inside)
        lost = sum(not c.medida for c in inside)
        if waiting:
            return Ventana(end, inside, False, f"{waiting} vidas de la ventana sin acabar")
        if lost <= SIN_MEDIR_MAXIMO * len(inside):
            return Ventana(end, inside, True, "")
        why = f"{lost} de {len(inside)} vidas sin medir, más del 1 %"
        end += timedelta(days=1)
    return Ventana(end, inside, False, why)


def _n(value: Fraction | Decimal) -> str:
    return f"{float(value):.6f}"


def _grupo(name: str, cards: Sequence[Ficha]) -> str:
    results = [c.res for c in cards if c.res is not None]
    total = sum(results, Decimal(0))
    wins = sum(r > 0 for r in results)
    mean = _n(total / len(results)) if results else "—"
    return f"| {name} | {len(cards)} | {wins} | {_n(total)} | {mean} |"


def informe(censo: Censo, now: datetime) -> Iterator[str]:
    cards = censo.fichas
    ended = [c for c in cards if c.cerrada is not None and c.definitiva]
    window = ventana(censo)
    yield "# Lo simulado frente a la regla de Kraken\n"
    yield (
        f"Cuenta abierta el {censo.abierta.isoformat()}; informe del {now.isoformat()}, con lo "
        f"medido el {censo.hecho.isoformat()}{'' if censo.completo else ', sin acabar'}. En USD.\n"
    )
    yield "## La financiación (KS2)\n"
    if not window.concluida:
        yield (
            f"**Sin concluir:** {window.motivo}. Ningún resultado de una estrategia se da por "
            "válido con el modelo en este estado.\n"
        )
    elif window.cambia is None:
        yield "**No hay nada que concluir:** no se pagó ninguna comisión.\n"
    elif window.cambia:
        yield (
            "**El modelo se cambia por el exacto** antes de sacar conclusiones de ninguna "
            "estrategia: las diferencias pasan del 5 % de las comisiones.\n"
        )
    else:
        yield "**El modelo se mantiene:** las diferencias no pasan del 5 % de las comisiones.\n"
    measured = window.medidas
    lost = [c for c in window.vidas if not c.medida]
    zero = Fraction(0)
    yield f"- Ventana hasta el {window.fin.isoformat()}: {len(window.vidas)} vidas."
    yield f"- Medidas: {len(measured)}. Sin medir: {len(lost)}, y no cuentan como un error de cero."
    yield f"- Asentado: {_n(sum((c.asentado for c in measured), zero))}."
    yield f"- Exacto: {_n(sum((c.exacto for c in measured), zero))}."
    signed = sum((c.asentado - c.exacto for c in measured), zero)
    yield f"- Diferencia, con su signo: {_n(signed)}."
    for i, part in enumerate(("la cantidad", "el precio", "los redondeos")):
        yield f"  - por {part}: {_n(sum((c.partes[i] for c in measured), zero))}."
    absolute = sum((c.absoluta for c in measured), zero)
    yield f"- Suma de las diferencias de cada hora en valor absoluto: {_n(absolute)}."
    fees = sum((c.comisiones for c in measured), Decimal(0))
    yield f"- Comisiones de esas mismas vidas: {_n(fees)}.\n"
    yield "## La liquidación (KS8)\n"
    yield (
        "El resultado de las acreditadas está condicionado a haber pasado esta comprobación: no es "
        "el de todas las señales, porque lo apartado se concentra en los movimientos extremos.\n"
    )
    families = sorted({c.familia for c in ended})
    for family in (None, *families):
        yield f"### {family or 'Todas las estrategias'}\n"
        yield "| Vidas cerradas | Cuántas | Ganan | Resultado | Media |"
        yield "|---|---|---|---|---|"
        chosen = [c for c in ended if family in (None, c.familia)]
        for name, judged in GRUPOS:
            yield _grupo(name, [c for c in chosen if judged in (None, c.juicio)])
        yield ""
    yield f"Sin acabar: {len(cards) - len(ended)} vidas (abiertas o pendientes).\n"
    yield from _apartadas([c for c in cards if c.juicio is not Juicio.ACREDITADA or c.falta])
    yield "## Las ejecuciones a más del 1 % del mejor precio\n"
    far = [(c, line) for c in cards for line in c.lejos]
    yield f"Son {len(far)}. Sin su libro para mirarlo: {sum(c.sin_libro for c in cards)}.\n"
    for card, line in far:
        yield f"- {card.vida} ({card.simbolo}): {line}"


def _apartadas(cards: Iterable[Ficha]) -> Iterator[str]:
    yield "## Cada vida discutible o sin medir\n"
    yield "| Vida | Contrato | Cierre | Liquidación | Motivo | Financiación | Resultado |"
    yield "|---|---|---|---|---|---|---|"
    for c in cards:
        end = "abierta" if c.cerrada is None else c.cerrada.isoformat()
        end += "" if c.definitiva or c.cerrada is None else " (pendiente)"
        funding = c.falta or "medida"
        result = "—" if c.res is None else _n(c.res)
        why = "; ".join(c.motivos) or "—"
        cells = (c.vida, c.simbolo, end, c.juicio.value, why, funding, result)
        yield f"| {' | '.join(cells)} |"
    yield ""


def escribe_informe(folder: Path, now: datetime) -> None:
    _escribe(folder / "informe.md", "\n".join(informe(lee_censo(folder), now)) + "\n")


@contextmanager
def solo_lee(role: str) -> Iterator[psycopg.Connection]:
    base = os.environ.get("KBOT_CONTRASTE_DSN") or INSTANCES[KRAKEN].dsn(role)
    with connect(base, INSTANCES[KRAKEN]) as conn:
        conn.execute("SET default_transaction_read_only = on")
        conn.commit()
        yield conn


def recientes() -> list[str]:
    with solo_lee("kbot_ingest") as conn:
        return [symbol for (symbol,) in conn.execute(RECIENTES).fetchall()]


def _cuenta(path: Path) -> int | None:
    """Of which account a census is; None if it is not one."""
    try:
        said = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None
    found = said.get("cuenta") if isinstance(said, dict) else None
    return found if type(found) is int else None


def empieza(folder: Path, account: int, now: datetime) -> None:
    """That there is a new attempt, before anything that may fail (F5K2-15): from here on, neither
    the census nor the report say what the measure of before said. Only the folder of another
    account is left as it is: what is not a census of any concludes nothing (F5K2-17)."""
    path = folder / "censo.json"
    there = path.exists()
    whose = _cuenta(path) if there else None
    if whose is not None and whose != account:
        raise ContrasteError(f"the folder is of the account {whose}")
    _escribe(
        folder / "informe.md",
        "# Lo simulado frente a la regla de Kraken\n\n**Sin concluir:** la medida que empezó el "
        f"{now.isoformat()} no ha acabado, o no se ha hecho su informe.\n",
    )
    if there and whose is None:
        raise ContrasteError(f"{path} is not a census: it has to be looked at")
    if there:
        said = json.loads(path.read_text(encoding="utf-8"))
        said |= {"hecho": now.isoformat(), "completo": False, "vidas": {}}
        _escribe(path, json.dumps(said, ensure_ascii=False, indent=1) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lo simulado frente a la regla de Kraken")
    orders = parser.add_subparsers(dest="orden", required=True)
    rates = orders.add_parser("tasas", help="baja las tasas absolutas de unos contratos")
    rates.add_argument("carpeta", type=Path)
    rates.add_argument("contratos", nargs="*", help="sin ninguno, los del grabador")
    measure = orders.add_parser("medir", help="mide las vidas que no tienen su archivo")
    measure.add_argument("carpeta", type=Path)
    measure.add_argument("--cuenta", type=int, required=True)
    measure.add_argument("--tasas", type=Path, help="la carpeta de las tasas, si es otra")
    measure.add_argument("--informe", action="store_true", help="y después, el informe")
    measure.add_argument("--repositorio", type=Path, default=Path())
    measure.add_argument("--configuracion", type=Path)
    report = orders.add_parser("informe", help="escribe informe.md con lo medido")
    report.add_argument("carpeta", type=Path)
    given = parser.parse_args(argv)
    now = datetime.now(UTC)
    try:
        if given.orden == "tasas":
            asyncio.run(baja(given.carpeta, given.contratos or recientes()))
            return 0
        if given.orden == "informe":
            escribe_informe(given.carpeta, now)
            return 0
        empieza(given.carpeta, given.cuenta, now)
    except (ContrasteError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    try:
        config = given.configuracion or given.repositorio / "config" / "procesos-kraken.json"
        modelo = leer(config, given.repositorio).modelo
    except (ConfiguracionInvalida, ContrasteError, OSError) as error:
        print(error, file=sys.stderr)
        return 2
    try:
        with solo_lee("kbot_broker") as conn:
            return mide(given.carpeta, conn, given.cuenta, modelo, now, given.tasas)
    finally:  # that of a measure that did not end says so: the one of the day before does not
        if given.informe and (given.carpeta / "censo.json").exists():
            escribe_informe(given.carpeta, now)


if __name__ == "__main__":
    sys.exit(main())
