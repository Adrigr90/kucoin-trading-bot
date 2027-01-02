"""The copy of the headlines out of the server (``02`` §11.1). Rules, as "CT<n> | what failed":

CT1 an answer is kept only with the bytes its line says; CT2 nothing kept is written over;
CT3 an index only grows, by whole lines; CT4 what is missing is said and asked for again;
CT5 nothing of the package decides where it is written; CT6 a list that is not whole is a failure;
CT7 one copy at a time.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from tools import trae_titulares as herramienta
from tools.trae_titulares import CERROJO, TOPE, copia, desempaqueta, huella, ordenes, por_ssh

DIA = "2026-12-31"
INDICE = f"{DIA}/indice.jsonl"


def check(rule: str, good: bool, what: str) -> None:
    assert good, f"{rule} | {what}"


class Servidor:
    """What the recorder has written, and what was asked of it."""

    def __init__(self) -> None:
        self.archivos: dict[str, bytes] = {INDICE: b""}
        self.pedidos: list[list[str]] = []

    def responde(self, cuerpo: bytes, fuente: str = "bce", **otros: object) -> str:
        sha256 = hashlib.sha256(cuerpo).hexdigest()
        nombre = f"{fuente}_{sha256}.gz"
        self.archivos[f"{DIA}/{nombre}"] = gzip.compress(cuerpo, mtime=0)
        self.anota({"fuente": fuente, "sha256": sha256, "archivo": nombre, **otros})
        return f"{DIA}/{nombre}"

    def anota(self, linea: Mapping[str, object]) -> None:
        self.archivos[INDICE] += json.dumps(linea).encode() + b"\n"

    def __call__(self, nombres: Sequence[str]) -> Mapping[str, bytes]:
        self.pedidos.append(list(nombres))
        if not nombres:
            return {n: d for n, d in self.archivos.items() if n.endswith(".jsonl")}
        return {n: self.archivos[n] for n in nombres if n in self.archivos}


def en(raiz: Path) -> dict[str, bytes]:
    return {
        p.relative_to(raiz).as_posix(): p.read_bytes()
        for p in raiz.rglob("*")
        if p.is_file() and p.name != CERROJO
    }


@pytest.fixture
def servidor() -> Servidor:
    return Servidor()


def test_it_brings_what_is_new_and_nothing_twice(servidor: Servidor, tmp_path: Path) -> None:
    servidor.responde(b"uno")
    servidor.anota({"fuente": "bce", "codigo": 304, "sha256": "x"})
    check("CT1", copia(tmp_path, servidor) == (1, 2, []), "the first copy")
    check("CT1", en(tmp_path) == servidor.archivos, "it is not what the server has")
    second = servidor.responde(b"dos")
    servidor.pedidos.clear()
    check("CT2", copia(tmp_path, servidor) == (1, 1, []), "the second copy")
    check("CT2", servidor.pedidos == [[], [second]], f"asked: {servidor.pedidos}")
    check("CT2", copia(tmp_path, servidor) == (0, 0, []), "with nothing new")
    check("CT1", en(tmp_path) == servidor.archivos, "at the end")


def test_a_damaged_answer_is_said_and_does_not_stop_the_others(
    servidor: Servidor, tmp_path: Path
) -> None:
    bad, good = servidor.responde(b"uno"), servidor.responde(b"dos")
    whole = servidor.archivos[bad]
    for damaged in (b"", b"no es gzip", whole[:-1], whole + b"x", gzip.compress(b"otra")):
        servidor.archivos[bad] = damaged
        _, _, malos = copia(tmp_path, servidor)
        check("CT1", len(malos) == 1 and bad in malos[0], f"{damaged!r}: {malos}")
        check("CT1", set(en(tmp_path)) == {INDICE, good}, f"{damaged!r}: kept")
    del servidor.archivos[bad]
    check("CT4", len(copia(tmp_path, servidor)[2]) == 1, "it is missing and nobody says it")
    servidor.archivos[bad] = whole
    check("CT4", copia(tmp_path, servidor) == (1, 0, []), "it is not asked for again")
    check("CT4", en(tmp_path) == servidor.archivos, "at the end")


def test_the_answer_kept_here_is_not_touched(servidor: Servidor, tmp_path: Path) -> None:
    name = servidor.responde(b"uno")
    copia(tmp_path, servidor)
    (tmp_path / name).write_bytes(b"roto")
    nuevas, _, malos = copia(tmp_path, servidor)
    check("CT2", nuevas == 0 and len(malos) == 1, f"{malos}")
    check("CT2", (tmp_path / name).read_bytes() == b"roto", "written over")


@pytest.mark.parametrize("change", ["other", "shorter", "gone"])
def test_an_index_that_does_not_go_on_stays(
    servidor: Servidor, tmp_path: Path, change: str
) -> None:
    servidor.responde(b"uno")
    servidor.responde(b"dos")
    copia(tmp_path, servidor)
    kept, lines = en(tmp_path), servidor.archivos[INDICE]
    servidor.archivos[INDICE] = {
        "other": lines.replace(b"bce", b"bea", 1) + b"{}\n",
        "shorter": lines.splitlines(keepends=True)[0],
        "gone": b"",
    }[change]
    _, new, malos = copia(tmp_path, servidor)
    check("CT3", new == 0 and len(malos) == 1, f"{malos}")
    check("CT3", en(tmp_path) == kept, "something kept has changed")


def test_a_line_being_written_waits(servidor: Servidor, tmp_path: Path) -> None:
    servidor.responde(b"uno")
    whole = servidor.archivos[INDICE]
    servidor.archivos[INDICE] = whole + b'{"fuente": "b'
    check("CT3", copia(tmp_path, servidor) == (1, 1, []), "with half a line")
    check("CT3", (tmp_path / INDICE).read_bytes() == whole, "half a line is kept")
    servidor.archivos[INDICE] = whole + b"{}\n"
    check("CT3", copia(tmp_path, servidor) == (0, 1, []), "it does not go on")


@pytest.mark.parametrize(
    "archivo", ["../fuera.gz", "C:/fuera.gz", "bce_00.gz", "", 7, None, "BCE_" + "0" * 64 + ".gz"]
)
def test_a_name_that_is_not_of_an_answer(
    servidor: Servidor, tmp_path: Path, archivo: object
) -> None:
    servidor.anota({"archivo": archivo, "sha256": hashlib.sha256(b"x").hexdigest()})
    servidor.archivos[f"{DIA}/{archivo}"] = gzip.compress(b"x")
    inside = tmp_path / "copia"
    _, _, malos = copia(inside, servidor)
    check("CT5", len(malos) == 1, f"{malos}")
    check("CT5", servidor.pedidos == [[]], "it was asked for")
    check("CT5", set(en(tmp_path)) == {f"copia/{INDICE}"}, "written elsewhere")


def test_a_name_with_another_fingerprint(servidor: Servidor, tmp_path: Path) -> None:
    """Its bytes are the ones of the line, and its name says others."""
    name = f"bce_{'0' * 64}.gz"
    servidor.archivos[f"{DIA}/{name}"] = gzip.compress(b"x")
    servidor.anota({"archivo": name, "sha256": hashlib.sha256(b"x").hexdigest()})
    _, _, malos = copia(tmp_path, servidor)
    check("CT1", len(malos) == 1 and set(en(tmp_path)) == {INDICE}, f"{malos}")


def test_an_index_with_another_name(servidor: Servidor, tmp_path: Path) -> None:
    servidor.archivos["../indice.jsonl"] = b"{}\n"
    _, _, malos = copia(tmp_path / "copia", servidor)
    check("CT5", len(malos) == 1 and en(tmp_path) == {}, f"{malos}: {en(tmp_path)}")


def test_lines_that_cannot_be_read(servidor: Servidor, tmp_path: Path) -> None:
    servidor.archivos[INDICE] = b'\xff\n[]\n7\n"x"\n{"archivo": "a"}\n'
    check("CT3", copia(tmp_path, servidor) == (0, 5, []), "a line of the past stops the copy")


def test_an_answer_over_the_limit() -> None:
    check("CT1", huella(gzip.compress(b"0" * TOPE)) is not None, "at the limit")
    check("CT1", huella(gzip.compress(b"0" * (TOPE + 1))) is None, "over the limit")


def test_only_the_regular_files_of_the_package() -> None:
    paquete = io.BytesIO()
    with tarfile.open(fileobj=paquete, mode="w") as tar:
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.DIRTYPE):
            one = tarfile.TarInfo(f"tipo{kind!r}")
            one.type, one.linkname = kind, "a"
            tar.addfile(one)
        one = tarfile.TarInfo("a")
        one.size = 3
        tar.addfile(one, io.BytesIO(b"uno"))
    check("CT5", desempaqueta(paquete.getvalue()) == {"a": b"uno"}, "another kind passes")


def test_a_day_that_the_server_has_no_more(servidor: Servidor, tmp_path: Path) -> None:
    servidor.responde(b"uno")
    copia(tmp_path, servidor)
    kept = en(tmp_path)
    del servidor.archivos[INDICE]
    servidor.archivos["2027-01-01/indice.jsonl"] = b"{}\n"
    _, new, malos = copia(tmp_path, servidor)
    check("CT4", len(malos) == 1 and INDICE in malos[0], f"nobody says it: {malos}")
    check("CT4", new == 1, "the other day does not come")
    check("CT3", {n: d for n, d in en(tmp_path).items() if n in kept} == kept, "it was touched")


def test_two_copies_at_once(servidor: Servidor, tmp_path: Path) -> None:
    """The second one ends without touching anything: the first can never go back over it."""
    servidor.responde(b"uno")
    said: list[str] = []

    def slow(nombres: Sequence[str]) -> Mapping[str, bytes]:
        taken = servidor(nombres)
        if nombres:
            servidor.responde(b"dos")
            with pytest.raises(OSError, match="otra copia") as error:
                copia(tmp_path, servidor)
            said.append(str(error.value))
        return taken

    check("CT7", copia(tmp_path, slow) == (1, 1, []) and len(said) == 1, f"the first: {said}")
    check("CT7", copia(tmp_path, servidor) == (1, 1, []), "it does not go on afterwards")
    check("CT7", en(tmp_path) == servidor.archivos, "at the end")


def package(**files: bytes) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            one = tarfile.TarInfo(name)
            one.size = len(data)
            tar.addfile(one, io.BytesIO(data))
    return out.getvalue()


@pytest.mark.parametrize(
    ("names", "code", "good"),
    [
        ([], 0, True), ([], 1, True), ([], 2, False), ([], 90, False), ([], 255, False),
        (["a"], 0, True), (["a"], 2, True), (["a"], 90, False), (["a"], 255, False),
    ],
)  # fmt: skip
def test_how_the_server_ended_counts(
    monkeypatch: pytest.MonkeyPatch, names: list[str], code: int, good: bool
) -> None:
    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args, code, package(a=b"uno"), b"tar: lo que dijo")

    monkeypatch.setattr(herramienta.subprocess, "run", run)
    if good:
        check("CT6", por_ssh("x")(names) == {"a": b"uno"}, f"{code}: it is not what came")
    else:
        with pytest.raises(OSError, match=f"{code}: tar: lo que dijo"):
            por_ssh("x")(names)


def test_nothing_from_the_server_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        herramienta.subprocess, "run", lambda a, **_: subprocess.CompletedProcess(a, 1, b"", b"")
    )
    with pytest.raises(OSError, match="ssh"):
        por_ssh("x")([])


@pytest.mark.parametrize(
    ("what", "where"), [("capturas", "/kbot-sombra "), ("decisiones", "/kbot-sombra-decide ")]
)
def test_each_copy_looks_in_its_folder_and_has_its_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, what: str, where: str
) -> None:
    """A whole toma of the captures, with hundreds of answers, passes the limit of a headline."""
    servidor, asked = Servidor(), []
    servidor.responde(b"0" * (TOPE + 1), "diaria")

    def run(args: list[str], input: bytes, **_: object) -> subprocess.CompletedProcess[bytes]:
        asked.append(args[-1])
        names = input.decode().split("\0")[:-1]
        return subprocess.CompletedProcess(args, 0, package(**servidor(names)), b"")

    monkeypatch.setattr(herramienta.subprocess, "run", run)
    main = herramienta.main
    check("CT1", main([str(tmp_path / "a"), "--de", what]) == 0, "a toma is not brought")
    check("CT1", en(tmp_path / "a") == servidor.archivos, "it is not what the server has")
    check("CT1", len(asked) == 2 and all(where in x for x in asked), f"{asked}")
    asked.clear()
    check("CT1", main([str(tmp_path / "b")]) == 1, "over the limit of a headline")
    check("CT1", len(asked) == 2 and all("/kbot-titulares " in x for x in asked), f"{asked}")


BASH = os.environ.get("KBOT_TEST_BASH") or (shutil.which("bash") if os.name == "posix" else None)


@pytest.mark.skipif(BASH is None, reason="the commands of the server are of Linux")
def test_the_commands_of_the_server(tmp_path: Path) -> None:
    """The real ones, with a ``sudo`` that only runs what it is given."""
    raiz, day = tmp_path / "raiz", tmp_path / "raiz" / DIA
    day.mkdir(parents=True)
    (raiz / "estado.json").write_bytes(b"{}")
    (day / "indice.jsonl").write_bytes(b"{}\n")
    (day / "bce_1.gz").write_bytes(b"uno")

    def ends(command: str, given: bytes = b"") -> tuple[int, dict[str, bytes]]:
        assert BASH is not None
        done = subprocess.run(
            [BASH, "-c", 'sudo() { "$@"; }; ' + command],
            input=given, capture_output=True, timeout=60, check=False,
        )  # fmt: skip
        return done.returncode, desempaqueta(done.stdout) if done.stdout else {}

    todos, unas = ordenes(raiz.as_posix())
    check("CT6", ends(todos) == (0, {INDICE: b"{}\n"}), f"every index: {ends(todos)}")
    asked = f"{DIA}/bce_1.gz\0{DIA}/no.gz\0".encode()
    check("CT4", ends(unas, asked) == (2, {f"{DIA}/bce_1.gz": b"uno"}), f"{ends(unas, asked)}")
    check("CT5", ends(unas, b"--version\0")[0] == 2, "a name is an option")
    nowhere = ordenes((tmp_path / "no").as_posix())[0]
    check("CT6", ends(nowhere) == (90, {}), f"a list that fails: {ends(nowhere)}")
    half = ends(f"find() {{ echo {DIA}/indice.jsonl; return 1; }}; {todos}")
    check("CT6", half == (90, {}), f"a list cut short: {half}")
    (tmp_path / "indice.jsonl").write_bytes(b"outside")
    for listed in ("safe\\n../indice.jsonl", f"{DIA}/indice.jsonl\\n../indice.jsonl", "\\n/x"):
        two = ends(f"find() {{ printf '{listed}\\n'; }}; {todos}")
        check("CT6", two == (90, {}), f"a name of two lines: {listed}: {two}")
    if os.name == "posix":
        odd = raiz / "safe\n.."
        odd.mkdir()
        (odd / "indice.jsonl").write_bytes(b"{}\n")
        check("CT6", ends(todos) == (90, {}), f"a folder of two lines: {ends(todos)}")
        shutil.rmtree(odd)
    (day / "indice.jsonl").unlink()
    check("CT6", ends(todos) == (90, {}), f"without indexes: {ends(todos)}")
