"""The 1-minute candles of the development of Kraken's contracts, on the PC (02 §7.12.6): what
``b_d``, ``g`` and ``T_max`` are measured with. Public, read only, and by hand::

    python -m kbot.kraken.historia RAIZ [--primeros 20] [CONTRATO ...]

* **The files are those of ``kbot.history``,** a pair for each day, and they are read with the same
  code: ``RAIZ/last`` and ``RAIZ/mark`` are two histories. In both the column ``series`` says
  ``last``, as that format does: the folder says which they are.
* **Nothing after the development:** its window is [19 Nov 2024, 1 Feb 2026), and no other can be
  asked for. The validation and the test are not read here.
* **Which contracts:** those given, or the first ones of the universe of now (§7.10.4). The two
  answers they come from are kept whole, with the date of opening of each contract.
* **Kraken gives a candle for each minute,** also without trades, with a volume of 0. It does not
  give the turnover: it is volume by close, an approximation that nothing measures with.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import httpx
import structlog

from kbot.backtest.partitions import HISTORY_START, VALIDATION_START
from kbot.core.clock import SystemClock
from kbot.history.coverage import Window
from kbot.history.download import RETRY_SECONDS, Descarga, Instrument
from kbot.kraken.referencia import DatoError, lista, perpetuos, universo, velas
from kbot.kraken.rest import KrakenError, Respuesta, Rest
from kbot.kraken.traductor import nombre
from kbot.market.last_candles import Ohlcv
from kbot.market.timeutil import to_milliseconds

log = structlog.get_logger("kbot.kraken.historia")
SERIES = {"last": "velas.trade", "mark": "velas.mark"}
POR_PETICION = 2000  # candles in an answer [H, 30 Dec 2026]
VENTANA = Window(HISTORY_START, VALIDATION_START)
MARKET = "FUTURES"


class Historia(Descarga):
    """One of the two series."""

    def __init__(
        self, rest: Rest, root: Path, serie: str, *, retry_seconds: float | None = None
    ) -> None:
        super().__init__(root / serie, retry_seconds=RETRY_SECONDS)
        self._rest = rest
        self._ruta = SERIES[serie]

    def _tamano(self, instrument: Instrument) -> int:
        return POR_PETICION

    async def _fetch(
        self, instrument: Instrument, first: datetime, last: datetime
    ) -> list[Ohlcv] | None:
        params = {"from": to_milliseconds(first) // 1000, "to": to_milliseconds(last) // 1000}
        try:
            given = await self._rest.pide(
                self._ruta, symbol=nombre(instrument.symbol), params=params
            )
            found = velas(given.datos)
        except (KrakenError, DatoError, httpx.HTTPError) as exc:
            log.warning(
                "historia_sin_respuesta",
                symbol=instrument.symbol,
                first=first.isoformat(),
                error=f"{type(exc).__name__}: {exc}"[:200],
            )
            return None
        return [v.ohlcv(v.volume * v.close) for v in found if first <= v.minuto <= last]


def _guarda(root: Path, name: str, given: Respuesta) -> None:
    folder = root / "contratos"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}_{given.recibida:%Y%m%dT%H%M%SZ}.json"
    text = given.texto.encode()
    path.write_bytes(text)
    path.with_suffix(".sha256").write_text(hashlib.sha256(text).hexdigest() + "\n", "ascii")


async def contratos(rest: Rest, root: Path, first: int) -> list[str]:
    """The first ones of the universe of now, and what it was made with."""
    known, tickers = await rest.pide("instruments"), await rest.pide("tickers")
    _guarda(root, "instruments", known)
    _guarda(root, "tickers", tickers)
    chosen = universo(
        perpetuos(lista(known.datos, "instruments")),
        lista(tickers.datos, "tickers"),
        evaluated_at=tickers.recibida,
    )
    return [entry.symbol for entry in chosen[:first]]


async def baja(root: Path, symbols: Sequence[str], first: int) -> int:
    """All of them, one after another. How many days are left without closing."""
    clock, left = SystemClock(), 0
    async with Rest() as rest:
        ranked = await contratos(rest, root, first)
        for symbol in symbols or ranked:
            for serie in SERIES:
                history = Historia(rest, root, serie)
                days = await history.instrument(Instrument(MARKET, symbol), VENTANA, clock.now())
                opened = sum(not d.closed for d in days)
                left += opened
                said = {"symbol": symbol, "serie": serie, "dias": len(days), "sin_cerrar": opened,
                        "velas": sum(d.rows for d in days)}  # fmt: skip
                print(json.dumps(said), flush=True)
    return left


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Las velas del desarrollo de Kraken")
    parser.add_argument("raiz", type=Path)
    parser.add_argument("contratos", nargs="*")
    parser.add_argument("--primeros", type=int, default=20)
    given = parser.parse_args(argv)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(30))
    return 1 if asyncio.run(baja(given.raiz, given.contratos, given.primeros)) else 0


if __name__ == "__main__":
    sys.exit(main())
