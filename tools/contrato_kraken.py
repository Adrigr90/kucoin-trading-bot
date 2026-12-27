"""Kraken as it answers today, against what the recorder supposes of it (02 §7.10.11). By hand:
read only, public, without a key.

    python -m tools.contrato_kraken [--segundos 150] [--contratos 20]

It asks once by every REST route, follows the contracts with the most turnover through the real
client and translator, and compares the candles of the minutes that it saw whole with those that
Kraken's REST gives. One line for each thing, BIEN or MAL, and it ends with 1 if any is MAL. A
whole minute needs up to two minutes and a half of capture.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from kbot.kraken.rest import Rest
from kbot.kraken.traductor import Contrato, Salida, Traductor, simbolo
from kbot.kraken.ws import Conexion, suscripciones
from kbot.kucoin.ws import ConnectionPacer

MINUTO_S = 60
ESPERA_S = 15  # after a minute, until Kraken gives its candle
CAMPOS = ("o", "h", "l", "c", "v")
CAMPOS_REST = ("open", "high", "low", "close", "volume")
# What each route has to carry: the list, and the fields of each of its rows.
FORMAS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "instruments": (
        "instruments",
        ("symbol", "tradeable", "tickSize", "contractValueTradePrecision", "category"),
    ),
    "tickers": ("tickers", ("symbol", "volumeQuote", "suspended")),
    "funding": ("rates", ("timestamp", "relativeFundingRate")),
    "velas.trade": ("candles", ("time", *CAMPOS_REST)),
    "velas.mark": ("candles", ("time", *CAMPOS_REST)),
    "velas.spot": ("candles", ("time", *CAMPOS_REST)),
    "ejecuciones": ("elements", ("timestamp", "event")),
    "precios": ("elements", ("timestamp", "event")),
}


def forma(ruta: str, datos: Mapping[str, Any]) -> str | None:
    """What an answer lacks, or None. Among tickers, only the perpetuals count."""
    lista, fields = FORMAS[ruta]
    rows = datos.get(lista)
    if not isinstance(rows, list) or not rows:
        return f"no {lista}"
    if ruta in ("instruments", "tickers"):
        rows = [r for r in rows if simbolo(r.get("symbol", "")) is not None]
        rows = [
            r for r in rows if r.get("tradeable", "True") is not False and not r.get("suspended")
        ]
    if not rows:
        return f"no perpetual in {lista}"
    missing = Counter(name for row in rows for name in fields if name not in row)
    return f"without {dict(missing)} in {len(rows)} rows" if missing else None


def decimales(value: object) -> int:
    exponent = Decimal(str(value)).normalize().as_tuple().exponent
    return max(0, -int(exponent))


def compara(own: Mapping[int, Mapping[str, Any]], rest: Iterable[Mapping[str, Any]]) -> list[str]:
    """KR6: the prices and the volume of each own candle, by its minute in seconds, against those
    of REST, that gives it in ms."""
    theirs = {int(row["time"]): row for row in rest}
    wrong = []
    for start, candle in sorted(own.items()):
        row = theirs.get(start * 1000)
        mine = [Decimal(candle[name]) for name in CAMPOS]
        if row is None or mine != [Decimal(row[name]) for name in CAMPOS_REST]:
            wrong.append(f"{start}: {mine} and {row}")
    return wrong


class Informe:
    def __init__(self) -> None:
        self.mal = 0

    def dice(self, bien: bool, what: str, detail: object = "") -> None:
        self.mal += not bien
        print(f"{'BIEN' if bien else 'MAL '}  {what}: {detail}", flush=True)


class Escucha:
    """The real connection and the real translator, as the service will join them."""

    def __init__(self, contratos: list[Contrato]) -> None:
        self.traductor = Traductor(contratos)
        self.total = Salida()
        self.velas: dict[str, dict[int, dict[str, Any]]] = {}
        self.cuenta: Counter[str] = Counter()
        self.estados: list[tuple[str, str]] = []
        self.hasta = 0.0  # until when it has heard everything
        self.conexion = Conexion(
            suscripciones(contratos),
            on_message=lambda m, at: self.toma(self.traductor.mensaje(m, at)),
            on_state=self.estado,
            pacer=ConnectionPacer(min_interval=0),
        )

    def estado(self, state: str, _at: datetime, detail: str) -> None:
        self.estados.append((state, detail))
        if state == "disconnected":
            self.traductor.conexion()

    def toma(self, out: Salida) -> None:
        for message in out.mensajes:
            topic, data = message["T"].split(".")[0], message["d"]
            self.cuenta[topic + message.get("dp", "")] += 1
            if topic == "kline":
                self.velas.setdefault(data["s"], {})[data["O"]] = data
        if out.repetir:
            self.conexion.repite(out.repetir)
        out.mensajes = []
        self.total.suma(out)

    async def corre(self, segundos: float) -> float:
        """The share of a core that it takes, once connected."""
        stop = asyncio.Event()
        task = asyncio.create_task(self.conexion.run(stop))
        end, used, since = time.monotonic() + segundos, 0.0, 0.0
        while time.monotonic() < end and not task.done():
            await asyncio.sleep(0.05)
            self.toma(self.traductor.pendientes(datetime.now(UTC)))
            if not since and any(state == "connected" for state, _ in self.estados):
                used, since = time.process_time(), time.monotonic()
        share = (time.process_time() - used) / (time.monotonic() - since) if since else 0.0
        self.hasta = time.time() - 1  # what comes while it closes is not looked at
        stop.set()
        await task
        return share


async def _rutas(rest: Rest, informe: Informe, nombre: str) -> dict[str, dict[str, Any]]:
    now = int(time.time())
    minute = now - now % MINUTO_S - 10 * MINUTO_S
    window = {"from": minute, "to": minute + 4 * MINUTO_S}
    history = {"since": minute * 1000, "before": (minute + MINUTO_S) * 1000, "sort": "asc"}
    asked: dict[str, dict[str, Any]] = {
        "instruments": {},
        "tickers": {},
        "funding": {"params": {"symbol": nombre}},
        **{f"velas.{kind}": {"symbol": nombre, "params": window} for kind in ("trade", "mark")},
        "velas.spot": {"symbol": nombre, "params": window},
        **{ruta: {"symbol": nombre, "params": history} for ruta in ("ejecuciones", "precios")},
    }
    answers = {}
    for ruta, options in asked.items():
        answer = await rest.pide(ruta, **options)
        wrong = forma(ruta, answer.datos)
        informe.dice(wrong is None, f"ruta {ruta}", wrong or f"{len(answer.texto)} caracteres")
        answers[ruta] = answer.datos
    for kind in ("trade", "mark", "spot"):
        given = [int(row["time"]) // 1000 for row in answers[f"velas.{kind}"]["candles"]]
        due = [minute + i * MINUTO_S for i in range(5)]
        informe.dice(given == due, f"velas.{kind}: los dos extremos entran", given)
    seconds = [int(row["timestamp"]) // 1000 for row in answers["precios"]["elements"]]
    informe.dice(
        set(range(minute, minute + MINUTO_S)) <= set(seconds),
        "precios: los 60 segundos de un minuto (KR7)",
        f"{len(seconds)} valores, {len(set(seconds))} segundos",
    )
    return answers


def _contratos(answers: Mapping[str, Mapping[str, Any]], most: int) -> list[Contrato]:
    listed = {row["symbol"]: row for row in answers["instruments"]["instruments"]}
    tickers = [row for row in answers["tickers"]["tickers"] if row["symbol"] in listed]
    tickers.sort(key=lambda row: -Decimal(row.get("volumeQuote", "0")))
    chosen = []
    for row in tickers:
        symbol, contract = simbolo(row["symbol"]), listed[row["symbol"]]
        if symbol is None or row.get("suspended") or len(chosen) == most:
            continue
        size = max(0, int(contract["contractValueTradePrecision"]))
        chosen.append(Contrato(symbol, decimales(contract["tickSize"]), size, len(chosen) < 10))
    return chosen


async def comprueba(segundos: float, contratos: int) -> int:
    informe = Informe()
    async with Rest() as rest:
        answers = await _rutas(rest, informe, "PF_XBTUSD")
        heard = Escucha(_contratos(answers, contratos))
        start = time.time()
        share = await heard.corre(segundos)
        states = [state for state, _ in heard.estados]
        informe.dice(states.count("connected") == 1, "conectada", heard.estados)
        informe.dice(heard.total.anomalias == [], "sin anomalías", heard.total.anomalias[:3])
        informe.dice(heard.total.saltos == [], "sin operaciones perdidas", heard.total.saltos[:3])
        informe.dice(bool(heard.cuenta["obu5"] and heard.cuenta["obu50"]), "libros", heard.cuenta)
        await asyncio.sleep(ESPERA_S)  # as the service does before it asks for a candle
        whole = 0
        for symbol, given in heard.velas.items():
            own = {
                at: candle for at, candle in given.items() if at + MINUTO_S < heard.hasta
            }  # closed
            window = {"from": int(start) - 2 * MINUTO_S, "to": int(time.time())}
            answer = await rest.pide("velas.trade", symbol=f"PF_{symbol[2:]}", params=window)
            wrong, whole = compara(own, answer.datos["candles"]), whole + len(own)
            if wrong:
                informe.dice(False, f"velas propias de {symbol} (KR6)", wrong[:2])
        rates = {t.symbol: t for t in heard.traductor.tasas()}
        informe.dice(len(rates) == contratos, "todas las tasas, con su hora", len(rates))
        mine = rates.get("PFXBTUSD")
        if mine is not None:
            answer = await rest.pide("funding", params={"symbol": "PF_XBTUSD"})
            stamp = f"{mine.desde:%Y-%m-%dT%H:%M:%SZ}"
            past = {row["timestamp"]: row["relativeFundingRate"] for row in answer.datos["rates"]}
            equal = stamp in past and Decimal(past[stamp]) == Decimal(mine.valor)
            informe.dice(equal, f"la tasa del canal es la de la historia de las {stamp}", mine)
        informe.dice(whole > 0, "velas propias iguales a las de REST, si no se dice otra", whole)
    print(f"CPU: {share:.1%} de un núcleo; retrocesos de la hora: {heard.total.retrocesos}")
    return 1 if informe.mal else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--segundos", type=float, default=150.0)
    parser.add_argument("--contratos", type=int, default=20)
    args = parser.parse_args(argv)
    return asyncio.run(comprueba(args.segundos, args.contratos))


if __name__ == "__main__":
    sys.exit(main())
