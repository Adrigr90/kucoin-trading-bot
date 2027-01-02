"""CI only: a Telegram of this machine, for ci/avisos.sh.

    python3 ci/telegram_falso.py <folder> <port>

Every request is a line of <folder>/peticiones.jsonl, with its instant and, of its key, the number
of the bot and nothing else. It answers as the real one does when all goes well, unless it is told
what to say: POST /dice has the answers of the next requests of a method, and POST /escribe, what
somebody writes to the bot."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Telegram(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, folder: Path, port: int) -> None:
        super().__init__(("127.0.0.1", port), Peticion)
        self.kept = folder / "peticiones.jsonl"
        self.lock = threading.Lock()
        self.orders: dict[str, list[tuple[int, dict]]] = {}
        self.written: list[dict] = []

    def answer(self, method: str, fields: dict) -> tuple[int, dict]:
        with self.lock:
            if self.orders.get(method):
                code, said = self.orders[method].pop(0)
                return code, said
        if method == "getMe":
            return 200, {"ok": True, "result": {"id": 1, "is_bot": True, "username": "kbot_ci_bot"}}
        if method == "getUpdates":
            return 200, {"ok": True, "result": self.updates(fields)}
        return 200, {"ok": True, "result": {"message_id": 1}}

    def updates(self, fields: dict) -> list[dict]:
        """From ``offset`` on, and those before are forgotten; with a negative one, the last ones.
        It waits up to ``timeout`` seconds for one."""
        offset, until = fields.get("offset", 0), time.monotonic() + fields.get("timeout", 0)
        while True:
            with self.lock:
                if offset < 0:
                    self.written = self.written[offset:]
                else:
                    self.written = [u for u in self.written if u["update_id"] >= offset]
                if self.written or time.monotonic() >= until:
                    return list(self.written)
            time.sleep(0.2)

    def control(self, what: str, said: dict) -> None:
        with self.lock:
            if what == "/dice":
                answers = [(code, body) for code, body in said["respuestas"]]
                self.orders.setdefault(said["metodo"], []).extend(answers)
            else:
                kind = said.get("tipo", "private")
                self.written.append({
                    "update_id": said["numero"],
                    "message": {
                        "chat": {"id": said["chat"], "type": kind},
                        "from": {"id": said["chat"], "is_bot": False},
                        "text": said["texto"],
                    },
                })  # fmt: skip


class Peticion(BaseHTTPRequestHandler):
    server: Telegram

    def do_POST(self) -> None:
        fields = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path in ("/dice", "/escribe"):
            self.server.control(self.path, fields)
            self.says(200, {})
            return
        at = time.time()
        key, method = self.path.removeprefix("/bot").split("/")
        code, said = self.server.answer(method, fields)
        bot = key.partition(":")[0]
        line = {"at": at, "bot": bot, "metodo": method, "campos": fields, "codigo": code}
        with self.server.lock, self.server.kept.open("a", encoding="utf-8") as file:
            file.write(json.dumps(line, ensure_ascii=False) + "\n")
        self.says(code, said)

    def says(self, code: int, said: dict) -> None:
        body = json.dumps(said).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None: ...


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    folder.mkdir(parents=True, exist_ok=True)
    Telegram(folder, int(sys.argv[2])).serve_forever()
