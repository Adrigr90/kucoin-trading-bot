"""CI only: a Kraken of this machine, for ci/sombra.sh and ci/lector.sh.

    python3 ci/kraken_falso.py <folder> <port>

It answers the questions of the capture (02 §12.9.4) with little, and every one is a line of
<folder>/peticiones.jsonl, with its instant. While <folder>/calla is there, it does not answer.
Of the daily candles it has those of every day, a hundred in each answer at most (§12.9.3). Each
number has twelve decimals of its own: wherever one is seen, it has come out of here."""

from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

FOLDER, PORT = Path(sys.argv[1]), int(sys.argv[2])
DAY, PAGE = 86400, 100
FIRST = int(datetime(2026, 4, 1, tzinfo=UTC).timestamp())  # before it, no candle
COINS = ("XBT", "ETH", "SOL", "ADA", "XRP")
NAMES = [f"PF_{coin}USD" for coin in COINS]
EXPIRE = ["FF_XBTUSD_270326", "FF_ETHUSD_270326"]
TICKERS = [{"symbol": x, "tag": "perpetual"} for x in NAMES] + [
    {"symbol": x, "tag": "quarter"} for x in EXPIRE
]
SAID = {
    "tickers": {"result": "success", "tickers": TICKERS},
    "instruments": {
        "result": "success",
        "instruments": [
            {
                "symbol": x,
                "category": "Layer 1",
                "tradeable": True,
                "platformsPermitted": ["europa"],
            }
            for x in NAMES + EXPIRE
        ],
    },
}
LOCK = threading.Lock()


def number(near: float, *what: object) -> str:
    """One near that, always the same for the same thing, and with decimals that no other has."""
    own = int(hashlib.sha256(repr(what).encode()).hexdigest(), 16) % 10**12
    return f"{int(near)}.{own:012}"


def days(name: str, since: int, until: int) -> dict[str, Any]:
    first = max(FIRST, -(-since // DAY) * DAY)
    every = range(first, until + 1, DAY)
    k = NAMES.index(name) + 1

    def price(at: int) -> float:
        return 1000 * k * (1 + 0.2 * math.sin(at / DAY / (9 * k)))

    candles = [
        {
            "time": at * 1000,
            "open": number(price(at - DAY), name, at, "open"),
            "close": number(price(at), name, at, "close"),
            "volume": number(500, name, at, "volume"),
        }
        for at in every[:PAGE]
    ]
    return {"candles": candles, "more_candles": len(every) > PAGE}


def said(path: str) -> Any:
    parts = urlsplit(path)
    *_, name, last = parts.path.split("/")
    if last != "1d":
        return SAID.get(last, {"de": path})
    asked = {k: int(v[0]) for k, v in parse_qs(parts.query).items()}
    since = asked["from"]
    return days(name, since, asked.get("to", since + 30 * DAY))  # the last one is being made


class Question(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        line = {"at": time.time(), "que": self.path}
        with LOCK, (FOLDER / "peticiones.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(line) + "\n")
        while (FOLDER / "calla").exists():
            time.sleep(0.1)
        body = json.dumps(said(self.path)).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


ThreadingHTTPServer(("127.0.0.1", PORT), Question).serve_forever()
