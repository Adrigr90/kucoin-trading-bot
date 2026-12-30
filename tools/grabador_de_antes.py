"""The recorder of Kraken that is installed today, writing in the base of the next version (02
§7.8.8 and §7.12.8, Q10).

Phase 2 of the installation migrates the base while the recorder of before goes on writing in it,
and can stop at any head in between; and phase 3 can take the recorder back. So its own tests of
the base, with its own code, have to pass at each head after the one it was made for.

    python -m tools.grabador_de_antes                 # every head, in a cluster with the roles
    python -m tools.grabador_de_antes --parte 1/4     # the first of four parts

Its tests make the base of Kraken themselves, and here it goes up with the migrations of now, to
each head. The code of before is taken from its tag into a folder apart, and what runs is checked
to be that one.
"""

from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final

from alembic.config import Config
from alembic.script import ScriptDirectory

INSTALADO: Final = "v0.3.0-kraken"
PRUEBAS: Final = ("tests/db/test_kraken_db.py",)
# What the 0012 changes on purpose, and is not of the recorder: from it on, an account can be opened
# (KR14 gives way to KS5 and KS6), and the services of the account read whose base it is.
AJENAS: Final = (
    "test_no_account_can_be_opened_in_the_base_of_kraken",
    "test_the_tools_of_the_copies_can_see_whose_base_it_is",
)
RAIZ: Final = Path(__file__).resolve().parents[1]
MIGRA: Final = "tests/db/migra.py"  # what its tests make their base with


def cabezas(raiz: Path) -> list[str]:
    """The migrations of a tree, from the first one to the last one."""
    script = ScriptDirectory.from_config(Config(str(raiz / "alembic.ini")))
    return [revision.revision for revision in script.walk_revisions()][::-1]


def nuevas(antes: Sequence[str], ahora: Sequence[str]) -> list[str]:
    """The heads that the recorder of before knows nothing of."""
    if list(ahora[: len(antes)]) != list(antes):
        raise SystemExit(f"{ahora} does not go on from {antes}")
    return list(ahora[len(antes) :])


def parte(heads: Sequence[str], k: int, n: int) -> list[str]:
    """The heads of the part ``k`` of ``n``, that go one after the other."""
    if not 1 <= k <= n:
        raise SystemExit(f"there is no part {k} of {n}")
    return list(heads[len(heads) * (k - 1) // n : len(heads) * k // n])


def extrae(etiqueta: str, carpeta: Path) -> None:
    """The tree of the tag, whole and without its history."""
    packed = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "archive", f"refs/tags/{etiqueta}^{{commit}}"],
        cwd=RAIZ,
        check=True,
        capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        tar.extractall(carpeta, filter="data")


def entorno(arbol: Path) -> dict[str, str]:
    """That of a process that sees the code of that tree, before what is installed."""
    paths = os.pathsep.join((str(arbol / "src"), str(arbol)))
    return dict(os.environ) | {"PYTHONPATH": paths}


def corre(arbol: Path, *orden: str) -> int:
    return subprocess.run([sys.executable, "-m", *orden], cwd=arbol, env=entorno(arbol)).returncode


def es_el_suyo(arbol: Path) -> bool:
    """What a process of that tree imports is of that tree."""
    said = subprocess.run(
        [sys.executable, "-c", "import kbot.kraken.grabador as s; print(s.__file__)"],
        cwd=arbol,
        env=entorno(arbol),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return Path(said).resolve().is_relative_to(arbol.resolve())


def sube_hasta(arbol: Path, head: str) -> None:
    """The base of the tests of that tree is the one of now, up to ``head``."""
    (arbol / MIGRA).write_text(
        f"""import os, subprocess, sys
ENV = os.environ | {{"PYTHONPATH": os.pathsep.join(({str(RAIZ / "src")!r}, {str(RAIZ)!r}))}}
ORDER = [sys.executable, {MIGRA!r}, "upgrade", {head!r}]
raise SystemExit(subprocess.run(ORDER, cwd={str(RAIZ)!r}, env=ENV).returncode)
""",
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--etiqueta", default=INSTALADO, help="the recorder in use")
    parser.add_argument("--parte", default="1/1", help="which heads: k/n")
    given = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as folder:
        antes = Path(folder)
        extrae(given.etiqueta, antes)
        if not es_el_suyo(antes):
            raise SystemExit(f"the code that runs is not the one of {given.etiqueta}")
        k, n = (int(number) for number in given.parte.split("/"))
        heads = parte(nuevas(cabezas(antes), cabezas(RAIZ)), k, n)
        fuera = [f"--deselect={path}::{name}" for path in PRUEBAS for name in AJENAS]
        bad = []
        for head in heads:
            sube_hasta(antes, head)
            code = corre(antes, "pytest", "-q", "-p", "no:cacheprovider", *PRUEBAS, *fuera)
            print(f"{'BIEN' if code == 0 else 'MAL'}  {given.etiqueta} en la {head}", flush=True)
            bad += [head] if code else []
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
