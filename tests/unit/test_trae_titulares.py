"""The copy of the headlines out of the server (``02`` §11.1). Rules, as "CT<n> | what failed":

CT1 an answer is kept only with the bytes its line says; CT2 nothing kept is written over;
CT3 an index only grows, by whole lines; CT4 what is missing is said and asked for again;
CT5 nothing of the package decides where it is written.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

from tools.trae_titulares import TOPE, copia, desempaqueta, huella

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
    return {p.relative_to(raiz).as_posix(): p.read_bytes() for p in raiz.rglob("*") if p.is_file()}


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
