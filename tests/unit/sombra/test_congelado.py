"""The freeze (``02`` §12.9.1 and §12.9.3): what is approved and tagged, and nothing else, decides
and counts; and the tool that writes it, once."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from kbot.sombra import congelado
from kbot.sombra.congelado import DE_FUERA, ESPECIFICACION, NUMEROS, RUTA, SECCION, SinCongelar
from tools import congela_sombra
from tools.congela_sombra import NoSeCongela, congela

LUNES = date(2027, 1, 18)
ETIQUETA = "v0.5.0-sombra"
A_TIEMPO = datetime(2027, 1, 15, 17, 59, tzinfo=UTC)
TEXTO = """## 12. Estrategias

### 12.8 Otra cosa

Nada.

### 12.9 La cartera

Las reglas.

#### 12.9.1 Dentro

Más reglas.

### 12.10 La siguiente

Otra.

## 13. Lo demás
"""


def copia(raiz: Path) -> Path:
    """What is frozen, and nothing else of the repository."""
    de_la_carpeta = sorted(Path(congelado.__file__).parent.glob("*.py"))
    for suelto in (*DE_FUERA, NUMEROS, *(f"src/kbot/sombra/{x.name}" for x in de_la_carpeta)):
        (raiz / suelto).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(congelado.RAIZ / suelto, raiz / suelto)
    (raiz / ESPECIFICACION).parent.mkdir(parents=True)
    (raiz / ESPECIFICACION).write_text(TEXTO, encoding="utf-8", newline="\n")
    return raiz


def git(raiz: Path, *orden: str) -> None:
    subprocess.run(
        ["git", "-C", str(raiz), "-c", "user.name=x", "-c", "user.email=x@x", *orden],
        check=True, capture_output=True,
    )  # fmt: skip


@pytest.fixture(scope="module")
def plantilla(tmp_path_factory):
    """A repository with a tag and a branch."""
    raiz = copia(tmp_path_factory.mktemp("congelado"))
    git(raiz, "init", "-q")
    git(raiz, "config", "core.autocrlf", "false")
    git(raiz, "add", ".")
    git(raiz, "commit", "-qm", "uno")
    git(raiz, "tag", "-a", ETIQUETA, "-m", "aprobada")
    git(raiz, "branch", "rama")
    return raiz


@pytest.fixture
def raiz(plantilla, tmp_path):
    return shutil.copytree(plantilla, tmp_path / "suya")


def test_the_list_of_what_they_load_is_the_real_one():
    """Every module of the folder, loaded by itself in a new Python."""
    programa = (
        "import importlib, pkgutil, sys, kbot.sombra as s;"
        "suyos = [f'kbot.sombra.{m.name}' for m in pkgutil.iter_modules(s.__path__)];"
        "[importlib.import_module(m) for m in suyos];"
        "print(*sorted(m.__file__ for n, m in sys.modules.items()"
        " if n == 'kbot' or n.startswith('kbot.')), sep='\\n')"
    )
    dice = subprocess.run(
        [sys.executable, "-c", programa], check=True, capture_output=True, text=True
    )
    cargados = {Path(x).relative_to(congelado.RAIZ).as_posix() for x in dice.stdout.splitlines()}
    de_dentro = {x for x in cargados if x.startswith("src/kbot/sombra/")}
    assert cargados - de_dentro == set(DE_FUERA)
    assert de_dentro | set(DE_FUERA) | {NUMEROS, SECCION} == set(congelado.huellas(congelado.RAIZ))


def test_the_section_is_all_of_it_and_only_it():
    suya = congelado.seccion(TEXTO.encode())
    assert suya.startswith(b"### 12.9 La cartera\n")
    assert suya.endswith("Más reglas.\n\n".encode())
    assert congelado.seccion(TEXTO.replace("\n", "\r\n").encode()) == suya
    ultima = TEXTO.partition("### 12.10")[0].encode()
    assert congelado.seccion(ultima) == suya
    assert congelado.seccion(ultima + b"## 13. Lo que sea\n") == suya
    with pytest.raises(SinCongelar):
        congelado.seccion(b"## 12. Estrategias\n")


def test_the_real_section_is_in_the_specification():
    suya = congelado.seccion((congelado.RAIZ / ESPECIFICACION).read_bytes()).decode()
    assert suya.count("\n#### 12.9.") == 11 and "\n## " not in suya and "\n### " not in suya


def test_the_line_ends_do_not_change_a_fingerprint(raiz):
    antes = congelado.huellas(raiz)
    for ruta in (NUMEROS, ESPECIFICACION, "src/kbot/sombra/reglas.py"):
        contenido = (raiz / ruta).read_bytes().replace(b"\r\n", b"\n")
        (raiz / ruta).write_bytes(contenido.replace(b"\n", b"\r\n"))
    assert congelado.huellas(raiz) == antes


def test_without_the_freeze_there_is_no_version(raiz):
    with pytest.raises(SinCongelar, match="no está congelado"):
        congelado.lee(raiz)


def test_what_is_frozen_is_read(raiz):
    ruta = congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    assert ruta == raiz / RUTA
    assert congelado.lee(raiz) == congelado.Congelado(ETIQUETA, LUNES)
    dicho = json.loads(ruta.read_text(encoding="utf-8"))
    assert set(dicho["archivos"]) == set(congelado.huellas(raiz))


@pytest.mark.parametrize(
    "ruta", [*DE_FUERA, NUMEROS, ESPECIFICACION, "src/kbot/sombra/cuenta.py",
             "src/kbot/sombra/nuevo.py"],
)  # fmt: skip
def test_a_file_that_changes_is_another_version(raiz, ruta):
    congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    with (raiz / ruta).open("ab") as f:  # at the end of the specification it is not of its section
        f.write(b"\n# otra cosa\n")
    if ruta == ESPECIFICACION:
        congelado.lee(raiz)
        texto = (raiz / ruta).read_text(encoding="utf-8").replace("Más reglas.", "Otras reglas.")
        (raiz / ruta).write_text(texto, encoding="utf-8", newline="\n")
    with pytest.raises(SinCongelar, match=f"no es la versión '{ETIQUETA}'"):
        congelado.lee(raiz)


def test_one_that_is_missing_is_another_version(raiz):
    congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    (raiz / "src/kbot/sombra/captura.py").unlink()
    with pytest.raises(SinCongelar, match=r"captura\.py"):
        congelado.lee(raiz)


@pytest.mark.parametrize(
    "dicho",
    [b"", b"[]", b"{}", b'{"etiqueta": "v1", "arranque": "lunes", "archivos": {}}',
     b'{"etiqueta": "v1", "arranque": "2027-01-18", "archivos": {}}'],
)  # fmt: skip
def test_a_freeze_that_is_not_understood_is_none(raiz, dicho):
    (raiz / RUTA).write_bytes(dicho)
    with pytest.raises(SinCongelar):
        congelado.lee(raiz)


def test_a_freeze_without_its_tag_is_none(raiz):
    ruta = congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    dicho = json.loads(ruta.read_text(encoding="utf-8")) | {"etiqueta": ""}
    ruta.write_text(json.dumps(dicho), encoding="utf-8")
    with pytest.raises(SinCongelar):
        congelado.lee(raiz)


@pytest.mark.parametrize(
    ("nombre", "de", "bien"),
    [
        ("kbot.sombra.toma", "src/kbot/sombra/toma.py", True),
        ("kbotica", "src/kbotica.py", True),  # it is not of the bot
        ("json", None, True),
        ("kbot.market.depth", "src/kbot/market/depth.py", False),
        ("kbot.sombra.toma", "../otra/src/kbot/sombra/toma.py", False),
        ("kbot.sin_fichero", None, False),
    ],
)
def test_nothing_else_of_the_bot_is_loaded(raiz, monkeypatch, nombre, de, bien):
    """Neither a module that is not frozen, nor one that is, but of another tree."""
    cargados = {
        "kbot": SimpleNamespace(__file__=str(raiz / "src/kbot/__init__.py")),
        nombre: SimpleNamespace(__file__=None if de is None else str(raiz / de)),
    }
    monkeypatch.setattr(congelado, "sys", SimpleNamespace(modules=cargados))
    if bien:
        congelado.solo_lo_congelado(raiz)
    else:
        with pytest.raises(SinCongelar, match=nombre):
            congelado.solo_lo_congelado(raiz)


# Who writes it.


@pytest.mark.parametrize(
    ("arranque", "ahora", "bien"),
    [
        (LUNES, A_TIEMPO, True),
        (LUNES, A_TIEMPO + timedelta(minutes=1), False),  # Friday at 18:00
        (LUNES + timedelta(days=7), A_TIEMPO + timedelta(days=7), True),
        (LUNES + timedelta(days=28), A_TIEMPO, True),  # the 15th of February is the last one
        (LUNES + timedelta(days=35), A_TIEMPO, False),
        (LUNES - timedelta(days=7), A_TIEMPO - timedelta(days=7), False),
        (LUNES + timedelta(days=1), A_TIEMPO, False),
    ],
)
def test_only_a_monday_and_in_time(arranque, ahora, bien):
    if bien:
        congela_sombra.a_tiempo(arranque, ahora)
    else:
        with pytest.raises(NoSeCongela):
            congela_sombra.a_tiempo(arranque, ahora)


def test_it_is_not_written_twice(raiz):
    ruta = congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    antes = ruta.read_bytes()
    with pytest.raises(NoSeCongela, match="ya hay"):
        congela(raiz, ETIQUETA, LUNES + timedelta(days=7), A_TIEMPO)
    assert ruta.read_bytes() == antes


def test_it_has_to_be_what_the_tag_has(raiz):
    for ruta in ("src/kbot/sombra/cuenta.py", DE_FUERA[2], NUMEROS, ESPECIFICACION):
        antes = (raiz / ruta).read_bytes()
        (raiz / ruta).write_bytes(antes.replace(b"reglas", b"normas") + b"\n")
        if ruta != ESPECIFICACION or b"normas" in (raiz / ruta).read_bytes():
            with pytest.raises(NoSeCongela, match="no es lo que hay en"):
                congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
        (raiz / ruta).write_bytes(antes)
    (raiz / "src/kbot/sombra/otro.py").write_text("x = 1\n")
    with pytest.raises(NoSeCongela, match=r"otro\.py"):
        congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    (raiz / "src/kbot/sombra/otro.py").unlink()
    (raiz / "src/kbot/sombra/captura.py").unlink()
    with pytest.raises(NoSeCongela, match=r"captura\.py"):
        congela(raiz, ETIQUETA, LUNES, A_TIEMPO)
    assert not (raiz / RUTA).exists()


def test_a_branch_is_not_a_tag(raiz):
    for nombre in ("rama", "v9", "HEAD"):
        with pytest.raises(NoSeCongela, match="git rev-parse"):
            congela(raiz, nombre, LUNES, A_TIEMPO)
    assert not (raiz / RUTA).exists()


def test_the_command_says_why_not(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["congela", "v1", "2027-01-19"])
    assert congela_sombra.main() == 1
    assert "no es un lunes" in capsys.readouterr().err
