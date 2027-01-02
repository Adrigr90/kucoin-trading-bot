"""The copy of the headlines, out of the server (``02`` §11.1), and those of the captures of
Kraken's offers (§12.9.4) and of what the portfolio that is followed wants each day (§12.9.3),
which are kept in the same way.

    python -m tools.trae_titulares C:/kbot_titulares
    python -m tools.trae_titulares C:/kbot_sombra/capturas --de capturas
    python -m tools.trae_titulares C:/kbot_sombra/decisiones --de decisiones

It runs on the owner's PC, reads the server by SSH and changes nothing there. It brings the indexes
first and the answers after them: the recorder writes a line after its answer, so every answer that
the brought lines name is already there to be brought.

**Nothing is taken on trust, and nothing kept is written over:**

* an answer is kept only if its bytes have the fingerprint of the lines that name it. It is
  decompressed up to the limit of the recorder and looked at by no parser;
* an index only grows: what is here has to be the beginning of what comes. If it is not, or if the
  server has it no more, the one here stays as it is and it is said;
* only one copy at a time works on a folder (F6T-05), with a lock that the system releases when
  the process ends;
* what the server could not list whole is not «nothing new»: the copy fails (F6T-04);
* the lines are written after the answers, and only the whole ones. An answer that is missing or
  damaged does not stop the rest of its day: it is said, and every later copy asks for it again.

It ends with 1 if something is not here whole, and with 0 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Final

SERVIDOR: Final = "ubuntu@92.5.8.202"
RAIZ: Final = "/var/lib/private/kbot-titulares"
TOPE: Final = 4 * 1024 * 1024  # bytes of an answer, as in the recorder
# What can be brought: where it is, and that limit. A toma of the captures has hundreds of answers:
# thirty times what the biggest one had on 2 Jan 2027.
DE: Final = {
    "titulares": (RAIZ, TOPE),
    "capturas": ("/var/lib/private/kbot-sombra", 64 * 1024 * 1024),
    "decisiones": ("/var/lib/private/kbot-sombra-decide", 64 * 1024 * 1024),
}
INDICE: Final = re.compile(r"\d{4}-\d{2}-\d{2}/indice\.jsonl")
RESPUESTA: Final = re.compile(r"[a-z][a-z0-9_]{0,30}_([0-9a-f]{64})(-\d{1,3})?\.gz")

CERROJO: Final = ".copia.lock"
UNA_LINEA: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}/indice\.jsonl"  # INDICE, for grep
SIN_LISTA: Final = 90  # what the remote command ends with when the indexes cannot be listed

# Given the names wanted, those that are there with their bytes; without names, every index. It
# raises OSError if it cannot say which indexes there are.
Trae = Callable[[Sequence[str]], Mapping[str, bytes]]


def ordenes(raiz: str) -> tuple[str, str]:
    """The two commands of the server, which only read: every index, and the answers whose names
    come by the input, never in the command. If ``find`` fails, ``tar`` does not run. Nor if a
    line of the list is not an index (F6T-07): a folder with a line feed in its name gives one
    line without a bar at least, and ``tar`` would read others as paths."""
    tar = f"sudo tar -C {raiz} -cf -"
    lista = f"sudo find {raiz} -mindepth 2 -maxdepth 2 -name indice.jsonl -printf '%P\\n'"
    todos = (
        f"n=$({lista}) || exit {SIN_LISTA}; "
        f"printf '%s\\n' \"$n\" | LC_ALL=C grep -Eqvx '{UNA_LINEA}'; "
        f"[ $? -eq 1 ] || exit {SIN_LISTA}; "
        f"printf '%s\\n' \"$n\" | {tar} --verbatim-files-from -T -"
    )
    return todos, f"{tar} --null -T -"


def por_ssh(servidor: str, raiz: str = RAIZ, plazo: float = 600) -> Trae:
    """How ``tar`` ended counts (F6T-04). 1 is that a file changed while it was read: an index
    that was growing, whose whole lines are good. 2 is that one is missing or cannot be read: of
    the answers, ``copia`` misses each one by its name; of the indexes, nobody would."""
    todos, unas = ordenes(raiz)

    def trae(nombres: Sequence[str]) -> Mapping[str, bytes]:
        hecho = subprocess.run(
            [ssh(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", servidor,
             unas if nombres else todos],
            input="".join(f"{n}\0" for n in nombres).encode(),
            capture_output=True, timeout=plazo, check=False,
        )  # fmt: skip
        if hecho.returncode not in ((0, 1, 2) if nombres else (0, 1)) or not hecho.stdout:
            dicho = hecho.stderr.decode(errors="replace").strip()[-300:]
            raise OSError(f"ssh acabó en {hecho.returncode}: {dicho}")
        return desempaqueta(hecho.stdout)

    return trae


@contextmanager
def a_solas(destino: Path) -> Iterator[None]:
    """One copy at a time on a folder, or OSError."""
    destino.mkdir(parents=True, exist_ok=True)
    with (destino / CERROJO).open("a+b") as f:
        try:
            if sys.platform == "win32":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise OSError(f"otra copia trabaja ya en {destino}") from error
        yield


def ssh() -> str:
    """The one of Windows, which talks to its agent of keys, if it is there."""
    windows = Path(os.environ.get("SYSTEMROOT", "/")) / "System32" / "OpenSSH" / "ssh.exe"
    return str(windows) if windows.is_file() else "ssh"


def desempaqueta(paquete: bytes) -> dict[str, bytes]:
    """In memory, and only the regular files: no path of the package reaches the disk."""
    salida: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(paquete), mode="r:") as tar:
        for miembro in tar:
            contenido = tar.extractfile(miembro) if miembro.isreg() else None
            if contenido is not None:
                salida[miembro.name] = contenido.read()
    return salida


def huella(comprimido: bytes, tope: int = TOPE) -> str | None:
    """That of the answer inside, or None if it is damaged or passes the limit."""
    lector = zlib.decompressobj(wbits=31)
    try:
        cuerpo = lector.decompress(comprimido, tope + 1)
    except zlib.error:
        return None
    if len(cuerpo) > tope or not lector.eof or lector.unused_data:
        return None
    return hashlib.sha256(cuerpo).hexdigest()


def nombradas(dia: str, lineas: bytes) -> dict[str, str]:
    """The answers that the lines name, with the fingerprint each one has to have. A line that
    cannot be read names nothing: the reader of the history skips it too."""
    salida: dict[str, str] = {}
    for linea in lineas.splitlines():
        try:
            dato = json.loads(linea)
            archivo, sha256 = dato["archivo"], dato["sha256"]
        except (ValueError, KeyError, TypeError):
            continue
        if isinstance(archivo, str) and (m := RESPUESTA.fullmatch(archivo)) and m[1] == sha256:
            salida[f"{dia}/{archivo}"] = sha256
        else:
            salida[f"{dia}/{archivo}"] = ""  # no bytes have this one
    return salida


def escribe(ruta: Path, datos: bytes) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_name(f".{ruta.name}.tmp")
    with temporal.open("wb") as f:
        f.write(datos)
        f.flush()
        os.fsync(f.fileno())
    temporal.replace(ruta)


def _leida(ruta: Path) -> bytes:
    return ruta.read_bytes() if ruta.exists() else b""


def copia(destino: Path, trae: Trae, tope: int = TOPE) -> tuple[int, int, list[str]]:
    """Returns the answers and the lines that are new, and what went wrong."""
    with a_solas(destino):
        return _copia(destino, trae, tope)


def _copia(destino: Path, trae: Trae, tope: int) -> tuple[int, int, list[str]]:
    malos: list[str] = []
    indices: dict[str, bytes] = {}
    del_servidor = trae(())
    for ruta in sorted(destino.glob("*/indice.jsonl")):
        nombre = ruta.relative_to(destino).as_posix()
        if nombre not in del_servidor:
            malos.append(f"{nombre}: ya no está en el servidor")
    for nombre, datos in sorted(del_servidor.items()):
        if not INDICE.fullmatch(nombre):
            malos.append(f"{nombre}: no es un índice")
            continue
        enteras = datos[: datos.rfind(b"\n") + 1]
        aqui = _leida(destino / nombre)
        if enteras.startswith(aqui):
            indices[nombre] = enteras
        elif not aqui.startswith(enteras):
            malos.append(f"{nombre}: el del servidor no continúa el de aquí")
        else:
            malos.append(f"{nombre}: el del servidor tiene menos líneas que el de aquí")
    pedidas = {n: nombradas(n.split("/")[0], datos) for n, datos in indices.items()}
    faltan = sorted(
        respuesta
        for las in pedidas.values()
        for respuesta, sha256 in las.items()
        if sha256 and huella(_leida(destino / respuesta), tope) != sha256
    )
    traidas = trae(faltan) if faltan else {}
    nuevas = lineas = 0
    for nombre, las in pedidas.items():
        for respuesta, sha256 in las.items():
            aqui_esta = destino / respuesta if sha256 else None
            if aqui_esta is not None and huella(_leida(aqui_esta), tope) == sha256:
                continue
            datos = traidas.get(respuesta, b"")
            if aqui_esta is None or huella(datos, tope) != sha256:
                malos.append(f"{respuesta}: falta o no tiene su huella")
            elif aqui_esta.exists():
                malos.append(f"{respuesta}: la de aquí está dañada, y no se toca")
            else:
                escribe(aqui_esta, datos)
                nuevas += 1
        antes = _leida(destino / nombre)
        if indices[nombre] != antes:
            escribe(destino / nombre, indices[nombre])
            lineas += indices[nombre].count(b"\n") - antes.count(b"\n")
    return nuevas, lineas, malos


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("destino", type=Path)
    parser.add_argument("--de", choices=sorted(DE), default="titulares")
    parser.add_argument("--servidor", default=SERVIDOR)
    args = parser.parse_args(argv)
    raiz, tope = DE[args.de]
    try:
        nuevas, lineas, malos = copia(args.destino, por_ssh(args.servidor, raiz), tope)
    except (OSError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        print(f"no se ha podido copiar: {error}", file=sys.stderr)
        return 1
    print(f"respuestas nuevas: {nuevas}; líneas nuevas: {lineas}; problemas: {len(malos)}")
    for malo in malos:
        print(f"  {malo}", file=sys.stderr)
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(main())
