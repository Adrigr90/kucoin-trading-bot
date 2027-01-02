"""The key of the bot of Telegram, from the owner's PC to the server (``02`` §13.3.6).

    python -m tools.pon_telegram

The owner runs it, in a window of their own. It asks for the key without showing it and gives it to
the server by the input of SSH: it is in no argument, in no variable of the environment and in no
file of this PC. Whoever develops kbot does not see it. What the server says, which is in Spanish,
is shown as it comes: a number that has to be written to the bot, to show which chat is theirs."""

from __future__ import annotations

import argparse
import getpass
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Final

from tools.trae_titulares import SERVIDOR, ssh

ORDEN: Final = "sudo bash /opt/kbot-avisos/deploy/install/15_telegram.sh"
CLAVE: Final = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{30,64}")
INTENTOS: Final = 3


def pide_la_clave(pide: Callable[[str], str] = getpass.getpass) -> str | None:
    print("Pega aquí la clave que te ha dado BotFather y pulsa Intro. No se ve al pegarla.")
    for _ in range(INTENTOS):
        key = pide("Clave: ").strip()
        if CLAVE.fullmatch(key):
            return key
        print("Eso no es una clave de BotFather. Son unos números, dos puntos y letras seguidas.")
    return None


def manda(clave: str, orden: Sequence[str]) -> int:
    """Runs ``orden`` with the key in its input, and shows what it says, line by line."""
    with subprocess.Popen(
        orden, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as server:
        assert server.stdin is not None  # noqa: S101 - both are pipes
        assert server.stdout is not None  # noqa: S101
        try:
            with server.stdin as its_input:
                its_input.write(clave.encode())
        except OSError:
            pass  # it has ended already: what it says comes now
        for line in server.stdout:
            print(line.decode(errors="replace").rstrip(), flush=True)
    return server.returncode


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--servidor", default=SERVIDOR)
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        print("Ábrelo tú en una ventana de PowerShell: aquí la clave se vería.", file=sys.stderr)
        return 2
    key = pide_la_clave()
    if key is None:
        print("No se ha enviado nada. Cópiala otra vez de BotFather y vuelve a empezar.")
        return 1
    print("Hablando con el servidor. Tarda unos segundos.")
    code = manda(
        key,
        [ssh(), "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", args.servidor, ORDEN],
    )
    if code:
        print("No ha terminado bien. Puedes volver a empezar, o decírselo a Claude.")
    return code


if __name__ == "__main__":
    sys.exit(main())
