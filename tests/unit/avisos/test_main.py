"""The programs as the server starts them (``02`` §13.3): another process, the real library of the
network, and a Telegram of this machine. What they write says nothing of the key (AV4)."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from kbot.avisos import __main__ as programa
from kbot.avisos.buzon import CARPETAS, Aviso, Buzon, MalConfigurado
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
        self.claves: list[str] = []  # of each request
        self.otras = False  # it may be asked with another key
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
        self.server.claves.append(key)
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
        assert server.otras or set(server.claves) <= {CLAVE}


@pytest.fixture
def casa(tmp_path) -> Path:
    for name in (*(f"avisos/buzon/{one}" for one in CARPETAS), "avisos/estado", "run", "claves"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "claves" / "telegram").write_text(f"{CLAVE}\n{CHAT}\n", "utf-8")
    (tmp_path / "claves" / "clave").write_text(CLAVE, "utf-8")  # the one of the pairing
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
        (CLAVE, f"{CHAT}\n{CHAT}", "", "el chat no es un número"),
        (CLAVE, str(CHAT), "http://example.com", "no es de esta máquina"),
        (CLAVE, str(CHAT), "https://127.0.0.1:1", "no es de esta máquina"),
    ],
)
def test_what_is_badly_set_up_is_said_without_saying_what_was_given(casa, key, chat, api, why):
    (casa / "claves" / "telegram").write_text(f"{key}\n{chat}\n", "utf-8")
    done = corre(casa, "envia", api)
    assert done.returncode == 2 and why in done.stderr
    assert key not in done.stdout + done.stderr and chat not in done.stdout + done.stderr


@pytest.mark.parametrize("given", ["", CLAVE, f"{CLAVE}\n", f"{CHAT}\n{CLAVE}", str(CHAT)])
def test_half_of_what_it_needs_sends_nothing(casa, telegram, given):
    (casa / "claves" / "telegram").write_text(given, "utf-8")
    done = corre(casa, "envia", telegram.api)
    assert done.returncode == 2 and telegram.pedido == []


def test_the_chat_is_paired_and_goes_alone_to_the_output(casa, telegram):
    (casa / "claves" / "telegram").unlink()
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


# Every program that the installer of the key runs is a step. At one of them the machine goes off:
# before it, or once it is done. Telegram and systemd are not here: who pairs is ``systemd-run``.
PASO = """\
#!/bin/bash
name="${0##*/}"
echo >>"$PASOS/$name"
step="$name.$(PATH="$DE_VERDAD" wc -l <"$PASOS/$name" | PATH="$DE_VERDAD" tr -d ' ')"
off() {
  [[ "$CORTE" != "$1 $step" ]] || { kill -KILL "$GUION"; exit 1; }
}
off antes
case "$name" in
  systemd-run) echo "$CHAT" ;;
  systemctl | sync) ;; # a cut of the program loses nothing that is written
  *) PATH="$DE_VERDAD" "$name" "$@" || exit ;;
esac
off despues
"""
PASOS = ("rm", "head", "tr", "sed", "grep", "awk", "systemd-run", "sync", "mv", "systemctl")


class Instalador:
    """``deploy/install/15_telegram.sh`` as it is, but for where its files are and who runs it."""

    def __init__(self, folder: Path) -> None:
        self.raiz, self.claves = folder, folder / "credenciales"
        for name in ("bin", "pasos", "credenciales"):
            (folder / name).mkdir()
        for name in PASOS:
            (folder / "bin" / name).write_text(PASO, "utf-8", newline="\n")
            (folder / "bin" / name).chmod(0o755)
        text = (RAIZ / "deploy" / "install" / "15_telegram.sh").read_text("utf-8")
        for before, after in (
            ("set -euo pipefail\n", "set -euo pipefail\nexport GUION=$$\n"),
            ('[[ $EUID -eq 0 ]] || stop "run as root"\n', ""),
            ("keys=/etc/kbot/credenciales\n", f"keys='{self.claves.as_posix()}'\n"),
            ("unit=/etc/systemd/system/", f"unit={(RAIZ / 'deploy' / 'systemd').as_posix()}/"),
        ):
            assert text.count(before) == 1
            text = text.replace(before, after)
        (folder / "guion.sh").write_text(text, "utf-8", newline="\n")

    def corre(self, key: str, chat: int, cut: str = "") -> tuple[int, list[str]]:
        """Its code, and the steps that it came to."""
        for one in (self.raiz / "pasos").iterdir():
            one.unlink()
        bash, real = shutil.which("bash"), os.environ["PATH"]
        assert bash is not None
        done = subprocess.run(
            [bash, str(self.raiz / "guion.sh")],
            input=key, capture_output=True, encoding="utf-8", timeout=60, check=False,
            env=os.environ | {
                "PASOS": (self.raiz / "pasos").as_posix(), "CORTE": cut, "CHAT": str(chat),
                "PATH": f"{self.raiz / 'bin'}{os.pathsep}{real}", "DE_VERDAD": _de_bash(bash),
            },
        )  # fmt: skip
        assert key not in done.stdout + done.stderr
        steps = {p.name: len(p.read_text("utf-8")) for p in (self.raiz / "pasos").iterdir()}
        return done.returncode, [
            f"{name}.{n}" for name, k in steps.items() for n in range(1, k + 1)
        ]


def _de_bash(bash: str) -> str:
    """Its own PATH, as it writes it: in Windows it is another one."""
    return subprocess.run(
        [bash, "-c", 'printf %s "$PATH"'], capture_output=True, encoding="utf-8", check=True,
        timeout=60,
    ).stdout  # fmt: skip


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_wherever_the_key_is_changed_and_cut_what_is_sent_goes_with_one_pair(
    casa, telegram, tmp_path, monkeypatch
):
    """F7E1-08. Each attempt has its own key and its own chat, and begins on what the one before
    left. Telegram takes anything here, a mixed pair too: what is loaded has to be a whole one."""
    (tmp_path / "instala").mkdir()
    installer, telegram.otras = Instalador(tmp_path / "instala"), True
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(casa / "claves"))
    monkeypatch.setenv("KBOT_TELEGRAM_API", telegram.api)
    box = Buzon(casa / "avisos" / "buzon", casa / "avisos" / "estado")

    def pareja(n: int) -> tuple[str, int]:
        return f"{1_000_000 + n}:{'A' * 30}{n:05}", 5_000_000 + n

    def manda(n: int) -> tuple[str, int]:
        """The unit begins: it is given the file as it is, and sends what waits."""
        shutil.copy(installer.claves / "telegram", casa / "claves" / "telegram")
        box.deja([Aviso(f"n{n}", "aviso", AVISO.at + timedelta(seconds=n), "🟠 Una prueba.")])
        del telegram.pedido[:], telegram.claves[:]
        try:
            assert programa.envia(casa / "avisos", casa / "run") == 0
        except MalConfigurado as error:
            raise AssertionError("what is loaded is not a whole pair") from error
        asked = zip(telegram.claves, telegram.pedido, strict=True)
        (pair,) = {(key, fields["chat_id"]) for key, (_, fields) in asked}
        return pair

    code, steps = installer.corre(*pareja(0))
    assert code == 0 and manda(0) == pareja(0)
    assert sorted(one for one in steps if "sync" in one or "mv" in one) == [
        "mv.1", "sync.1", "sync.2",
    ]  # fmt: skip
    there, published = 0, set()
    cuts = [f"{when} {step}" for step in steps for when in ("antes", "despues")]
    for n, cut in enumerate(cuts, start=1):
        code, _ = installer.corre(*pareja(n), cut=cut)
        assert code != 0, cut
        pair = manda(n)
        assert pair in (pareja(there), pareja(n)), cut
        if pair == pareja(n):
            there = n
            published.add(cut)
    after = {"sync.2", "systemctl.1", "systemctl.2", "systemctl.3", "rm.2"}  # the last, at its end
    assert published == {"despues mv.1", *(f"{w} {s}" for s in after for w in ("antes", "despues"))}
    # Repeated to its end, the new pair is there and nothing else.
    assert installer.corre(*pareja(999))[0] == 0 and manda(999) == pareja(999)
    assert [one.name for one in installer.claves.iterdir()] == ["telegram"]
    if os.name == "posix":
        assert stat.S_IMODE((installer.claves / "telegram").stat().st_mode) == 0o600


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
