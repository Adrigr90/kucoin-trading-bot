"""The programs as the server starts them (``02`` §13.3): another process, the real library of the
network, and a Telegram of this machine. What they write says nothing of the key (AV4)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from kbot.avisos import __main__ as programa
from kbot.avisos.buzon import CARPETAS, Aviso, Buzon
from kbot.core.clock import to_rfc3339

from .apoyo import CHAT, CLAVE

RAIZ = Path(__file__).resolve().parents[3]
AVISO = Aviso("una", "critica", datetime(2027, 1, 2, tzinfo=UTC), "🔴 Algo ha fallado.\n\n¿Y qué?")


class Telegram(ThreadingHTTPServer):
    """It answers what ``dice`` says, and keeps what it was asked."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Peticion)
        self.pedido: list[tuple[str, dict]] = []
        self.dice = lambda method, fields: (200, {"ok": True, "result": {"message_id": 1}})

    @property
    def api(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def de(self, method: str) -> list[dict]:
        return [fields for name, fields in self.pedido if name == method]


class Peticion(BaseHTTPRequestHandler):
    server: Telegram

    def do_POST(self) -> None:
        fields = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        key, method = self.path.removeprefix("/bot").split("/")
        assert key == CLAVE
        self.server.pedido.append((method, fields))
        code, said = self.server.dice(method, fields)
        body = json.dumps(said).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None: ...


@pytest.fixture
def telegram():
    with Telegram() as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def casa(tmp_path) -> Path:
    for name in (*(f"avisos/buzon/{one}" for one in CARPETAS), "avisos/estado", "run", "claves"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "claves" / "telegram").write_text(f"{CLAVE}\n", "utf-8")
    (tmp_path / "claves" / "telegram-chat").write_text(f"{CHAT}\n", "utf-8")
    box = tmp_path / "avisos" / "buzon"
    Buzon(box, tmp_path / "avisos" / "estado").deja([AVISO])
    now = to_rfc3339(datetime.now(UTC))
    (box / "latido.json").write_text(json.dumps({"at": now}), "utf-8")
    return tmp_path


def entorno(casa: Path, api: str | None = None, **more: str) -> dict[str, str]:
    given = {
        k: v for k, v in os.environ.items() if not k.startswith(("KBOT_", "HTTP_PROXY", "HTTPS_"))
    }
    given |= {
        "PYTHONPATH": str(RAIZ / "src"), "PYTHONUTF8": "1",
        "CREDENTIALS_DIRECTORY": str(casa / "claves"), "KBOT_TELEGRAM_API": api or "",
    }  # fmt: skip
    return {k: v for k, v in (given | more).items() if v}


def corre(casa: Path, order: str, api: str | None = None, **more: str):
    args = {
        "envia": ["--dir", str(casa / "avisos"), "--memoria", str(casa / "run")],
        "recoge": ["--dir", str(casa / "avisos"), "--resumenes", str(casa / "resumen")],
        "empareja": [],
    }[order]
    done = subprocess.run(
        [sys.executable, "-m", "kbot.avisos", order, *args],
        capture_output=True, encoding="utf-8", env=entorno(casa, api, **more), timeout=120,
        check=False,
    )  # fmt: skip
    secret = CLAVE.partition(":")[2]
    assert secret not in done.stdout + done.stderr
    for path in casa.rglob("*"):
        if path.is_file() and path.parent.name != "claves":
            assert secret not in path.read_text("utf-8")
    return done


def test_a_notice_goes_out_and_the_next_pass_has_nothing_to_send(casa, telegram):
    for _ in range(2):
        assert corre(casa, "envia", telegram.api).returncode == 0
    assert telegram.de("sendMessage") == [
        {
            "chat_id": CHAT, "text": AVISO.texto, "disable_notification": False,
            "link_preview_options": {"is_disabled": True},
        },
    ]  # fmt: skip
    box = Buzon(casa / "avisos" / "buzon")
    assert box.nombres("enviados") == [AVISO.nombre] and box.nombres("pendientes") == []


@pytest.mark.parametrize(
    ("code", "ends"), [(401, 1), (403, 1), (500, 0), (429, 0), (302, 1), (200, 0)]
)
def test_what_telegram_refuses_is_told_without_the_key(casa, telegram, code, ends):
    """A 200 that is not of Telegram is no answer."""
    telegram.dice = lambda *_: (code, {"ok": False, "description": f"/bot{CLAVE}/sendMessage"})
    done = corre(casa, "envia", telegram.api, KBOT_LOG_LEVEL="DEBUG")
    assert done.returncode == ends, done.stderr
    assert Buzon(casa / "avisos" / "buzon").nombres("pendientes") == [AVISO.nombre]


def test_without_anybody_at_the_other_side_the_notice_waits(casa, telegram):
    api = telegram.api
    telegram.shutdown()
    telegram.server_close()
    done = corre(casa, "envia", api)
    assert done.returncode == 0 and "Telegram no contesta (ConnectError)" in done.stdout
    assert Buzon(casa / "avisos" / "buzon").nombres("pendientes") == [AVISO.nombre]


def test_the_proxies_of_the_environment_are_not_used(casa, telegram):
    """The address of each request has the key: nobody in between has to see it."""
    other = {name: "http://127.0.0.1:9" for name in ("HTTP_PROXY", "ALL_PROXY", "http_proxy")}
    assert corre(casa, "envia", telegram.api, **other).returncode == 0
    assert len(telegram.de("sendMessage")) == 1


@pytest.mark.parametrize(
    ("key", "chat", "api", "why"),
    [
        ("sin-forma-de-clave", str(CHAT), "", "la clave no tiene la forma"),
        (CLAVE, "@kbot", "", "el chat no es un número"),
        (CLAVE, "-100123", "", "el chat no es un número"),
        (CLAVE, str(CHAT), "http://example.com", "no es de esta máquina"),
        (CLAVE, str(CHAT), "https://127.0.0.1:1", "no es de esta máquina"),
    ],
)
def test_what_is_badly_set_up_is_said_without_saying_what_was_given(casa, key, chat, api, why):
    (casa / "claves" / "telegram").write_text(key, "utf-8")
    (casa / "claves" / "telegram-chat").write_text(chat, "utf-8")
    done = corre(casa, "envia", api)
    assert done.returncode == 2 and why in done.stderr
    assert key not in done.stdout + done.stderr and chat not in done.stdout + done.stderr


def test_the_chat_is_paired_and_goes_alone_to_the_output(casa, telegram):
    (casa / "claves" / "telegram-chat").unlink()
    waiting: list[dict] = []

    def dice(method, fields):
        if method == "getMe":
            return 200, {"ok": True, "result": {"username": "kbot_bot"}}
        if method == "getUpdates":
            return 200, {"ok": True, "result": [u for u in waiting if fields["offset"] >= 0]}
        return 200, {"ok": True, "result": {}}

    telegram.dice = dice
    with subprocess.Popen(
        [sys.executable, "-m", "kbot.avisos", "empareja"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
        env=entorno(casa, telegram.api),
    ) as running:  # fmt: skip
        assert running.stderr is not None and running.stdout is not None
        shown = running.stderr.readline()
        waiting.append({"update_id": 7, "message": {
            "chat": {"id": CHAT, "type": "private"}, "from": {"id": CHAT, "is_bot": False},
            "text": shown.strip().rpartition(" ")[2],
        }})  # fmt: skip
        assert running.stdout.read() == f"{CHAT}\n"
        assert CLAVE not in shown + running.stderr.read()
    assert running.returncode == 0
    (greeting,) = telegram.de("sendMessage")
    assert greeting["chat_id"] == CHAT and "Nunca te mandará un enlace" in greeting["text"]


def test_without_a_chat_it_ends_badly_and_says_why(casa, telegram):
    telegram.dice = lambda *_: (401, {"ok": False, "error_code": 401})
    done = corre(casa, "empareja", telegram.api)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == "Telegram no reconoce la clave. Cópiala otra vez de BotFather.\n"


def test_one_pass_of_the_one_that_looks(casa):
    """Here there is no systemd to ask: it is a source that does not answer."""
    before = datetime.now(UTC)
    done = corre(casa, "recoge", PATH="")
    assert done.returncode == 0, done.stderr
    mark = json.loads((casa / "avisos" / "buzon" / "latido.json").read_text("utf-8"))["at"]
    assert mark >= to_rfc3339(before - timedelta(seconds=1))
    state = json.loads((casa / "avisos" / "estado" / "estado.json").read_text("utf-8"))
    assert "base" not in state["memoria"]


def test_with_an_account_it_looks_at_the_base_of_its_installation(casa, monkeypatch):
    asked = []

    class Recogida:
        def __init__(self, box, state, eyes) -> None:
            self.fallos: dict[str, str] = {}
            asked.append((eyes.cuenta, eyes.resumenes))
            eyes.conectar()

        def pasada(self, now: datetime) -> int:
            return 0

    monkeypatch.setattr("kbot.avisos.recogida.Recogida", Recogida)
    monkeypatch.setattr("kbot.db.conexion.connect", lambda dsn: asked.append(dsn))
    monkeypatch.setenv("KBOT_CUENTA", "7")
    given = ["recoge", "--dir", str(casa / "avisos"), "--resumenes", str(casa / "resumen")]
    assert programa.main(given) == 0
    assert asked[0] == (7, casa / "resumen") and "user=kbot_watchdog" in asked[1]


@pytest.mark.parametrize(
    ("order", "without"),
    [("recoge", ["httpx", "pyarrow", "numpy"]), ("envia", ["psycopg", "pyarrow", "numpy"])],
)
def test_each_program_loads_only_what_it_uses(casa, telegram, order, without):
    """They begin every minute, with a share of one processor."""
    code = (
        "import json, sys\nfrom kbot.avisos.__main__ import main\n"
        "ends = main(sys.argv[1:])\nprint('|'.join(sorted(sys.modules)))\nsys.exit(ends)"
    )
    args = {"envia": ["--memoria", str(casa / "run")], "recoge": ["--resumenes", str(casa / "r")]}
    done = subprocess.run(
        [sys.executable, "-c", code, order, "--dir", str(casa / "avisos"), *args[order]],
        capture_output=True, encoding="utf-8", env=entorno(casa, telegram.api), timeout=120,
        check=True,
    )  # fmt: skip
    loaded = set(done.stdout.splitlines()[-1].split("|"))
    assert "kbot.avisos.buzon" in loaded and not loaded & set(without)


@pytest.mark.parametrize("given", [[], ["otra"], ["recoge"], ["envia", "--dir", "x"]])
def test_an_order_that_is_not_one_ends_badly(given, capsys):
    with pytest.raises(SystemExit) as ended:
        programa.main(given)
    assert ended.value.code == 2
