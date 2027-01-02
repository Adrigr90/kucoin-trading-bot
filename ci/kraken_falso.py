"""CI only: a Kraken of this machine, for ci/sombra.sh.

    python3 ci/kraken_falso.py <folder> <port>

It answers the questions of the capture (02 §12.9.4) with little, and every one is a line of
<folder>/peticiones.jsonl, with its instant. While <folder>/calla is there, it does not answer."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FOLDER, PORT = Path(sys.argv[1]), int(sys.argv[2])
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
        "instruments": [{"symbol": x, "category": "Layer 1"} for x in NAMES + EXPIRE],
    },
}
LOCK = threading.Lock()


class Question(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        line = {"at": time.time(), "que": self.path}
        with LOCK, (FOLDER / "peticiones.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(line) + "\n")
        while (FOLDER / "calla").exists():
            time.sleep(0.1)
        body = json.dumps(SAID.get(self.path.rpartition("/")[2], {"de": self.path})).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


ThreadingHTTPServer(("127.0.0.1", PORT), Question).serve_forever()
