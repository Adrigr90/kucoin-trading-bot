"""F4-E4 (``02`` §6.11.7): the capture of the fees and of the instruments, on the PC, after C.

    uv run python -m tools.calibracion.capturar_comisiones <universo.csv.gz> <carpeta nueva>

With the read-only client of E1 and its single budget: «Get All Tickers» of Spot (S8), the
instrument of each Spot pair of the universe (class and ``takerFeeCoefficient``) and the
active Futures contracts (``takerFeeRate``, ``multiplier`` and ``firstOpenDate``). Apart, the
readable VIP fee table (S7), the one web page of the capture, by a plain HTTPS GET that only
follows redirects inside its own host. Each answer is kept exactly as it came, in a file that
is created new and never rewritten, and ``captura.json`` lists each one with its URL, its
reception time and its SHA-256. The calibration reads only these files (§6.11.2).
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from kbot.kucoin.rest import KucoinRestClient
from tools.calibracion.comisiones import FEE_PAGE, INDEX
from tools.calibracion.lector import CORTE

PAGE_HOST = urlsplit(FEE_PAGE).hostname
MAX_REDIRECTS = 3


def spot_pairs(universe_csv_gz: Path) -> list[str]:
    """The Spot pairs in the last universe before C, from the extraction (§6.11.3)."""
    text = gzip.decompress(universe_csv_gz.read_bytes()).decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(text)))
    return sorted(r["symbol"] for r in rows if r["market"] == "SPOT" and r["in_universe"] == "t")


class _Captura:
    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=False)  # always a new folder
        self.folder = folder
        self.respuestas: list[dict[str, str]] = []

    def keep(self, name: str, url: str, received: datetime, content: bytes) -> None:
        with (self.folder / name).open("xb") as file:  # never rewritten
            file.write(content)
        self.respuestas.append(
            {
                "archivo": name,
                "url": url,
                "recibido": received.astimezone(UTC).isoformat(),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )

    def close(self) -> None:
        content = json.dumps({"respuestas": self.respuestas}, ensure_ascii=False, indent=2)
        with (self.folder / INDEX).open("x", encoding="utf-8", newline="\n") as file:
            file.write(content + "\n")


async def _page(client: httpx.AsyncClient) -> tuple[str, bytes]:
    url = FEE_PAGE
    for _ in range(MAX_REDIRECTS + 1):
        response = await client.get(url)
        if response.status_code in (301, 302, 303, 307, 308):
            target = urljoin(url, response.headers["location"])
            parts = urlsplit(target)
            if parts.scheme != "https" or parts.hostname != PAGE_HOST:
                raise RuntimeError(f"the VIP page redirects out of {PAGE_HOST}: {target}")
            url = target
            continue
        response.raise_for_status()
        return url, response.content
    raise RuntimeError("too many redirects for the VIP page")


async def capture(
    folder: Path, spot: list[str], now: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> None:
    if now() < CORTE:
        raise RuntimeError(f"the capture is taken after C: from {CORTE.isoformat()}")
    captura = _Captura(folder)
    async with KucoinRestClient() as client:
        answer = await client.get("spot.all_tickers")
        captura.keep("todos_los_tickers.json", answer.url, answer.received_at, answer.text.encode())
        answer = await client.get("futures.contracts")
        captura.keep("contratos_futures.json", answer.url, answer.received_at, answer.text.encode())
        for symbol in spot:
            answer = await client.get(
                "uta.v2.instrument", params={"tradeType": "SPOT", "symbol": symbol}
            )
            captura.keep(
                f"instrumento_spot_{symbol}.json",
                answer.url,
                answer.received_at,
                answer.text.encode(),
            )
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=False, trust_env=False, headers={"User-Agent": "kbot"}
    ) as web:
        url, content = await _page(web)
        captura.keep("tabla_vip.html", url, now(), content)
    captura.close()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    universe, folder = Path(argv[0]), Path(argv[1])
    asyncio.run(capture(folder, spot_pairs(universe)))
    print(f"captura en {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
