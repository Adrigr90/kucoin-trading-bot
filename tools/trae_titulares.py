"""The copy of the headlines, out of the server (``02`` §11.1).

    python -m tools.trae_titulares C:/kbot_titulares

It runs on the owner's PC, reads the server by SSH and changes nothing there. It brings the indexes
first and the answers after them: the recorder writes a line after its answer, so every answer that
the brought lines name is already there to be brought.

**Nothing is taken on trust, and nothing kept is written over:**

* an answer is kept only if its bytes have the fingerprint of the lines that name it. It is
  decompressed up to the limit of the recorder and looked at by no parser;
* an index only grows: what is here has to be the beginning of what comes. If it is not, both stay
  as they are and it is said;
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
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

SERVIDOR: Final = "ubuntu@92.5.8.202"
RAIZ: Final = "/var/lib/private/kbot-titulares"
TOPE: Final = 4 * 1024 * 1024  # bytes of an answer, as in the recorder
INDICE: Final = re.compile(r"\d{4}-\d{2}-\d{2}/indice\.jsonl")
RESPUESTA: Final = re.compile(r"[a-z][a-z0-9_]{0,30}_([0-9a-f]{64})(-\d{1,3})?\.gz")

# Given the names wanted, those that are there with their bytes; without names, every index.
Trae = Callable[[Sequence[str]], Mapping[str, bytes]]


def por_ssh(servidor: str, plazo: float = 600) -> Trae:
    """Two fixed commands, which only read. The names go by the input, never in the command."""
    base = f"sudo tar -C {RAIZ} --ignore-failed-read --null -cf - -T -"
    todos = f"sudo find {RAIZ} -mindepth 2 -maxdepth 2 -name indice.jsonl -printf '%P\\0' | {base}"

    def trae(nombres: Sequence[str]) -> Mapping[str, bytes]:
        hecho = subprocess.run(
            [_ssh(), "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", servidor,
             base if nombres else todos],
            input="".join(f"{n}\0" for n in nombres).encode(),
            capture_output=True, timeout=plazo, check=False,
        )  # fmt: skip
        if not hecho.stdout:
            raise OSError(f"ssh: {hecho.stderr.decode(errors='replace').strip()[-300:]}")
        return desempaqueta(hecho.stdout)

    return trae


def _ssh() -> str:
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


def huella(comprimido: bytes) -> str | None:
    """That of the answer inside, or None if it is damaged or passes the limit."""
    lector = zlib.decompressobj(wbits=31)
    try:
        cuerpo = lector.decompress(comprimido, TOPE + 1)
    except zlib.error:
        return None
    if len(cuerpo) > TOPE or not lector.eof or lector.unused_data:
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


def copia(destino: Path, trae: Trae) -> tuple[int, int, list[str]]:
    """Returns the answers and the lines that are new, and what went wrong."""
    malos: list[str] = []
    indices: dict[str, bytes] = {}
    for nombre, datos in sorted(trae(()).items()):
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
        if sha256 and huella(_leida(destino / respuesta)) != sha256
    )
    traidas = trae(faltan) if faltan else {}
    nuevas = lineas = 0
    for nombre, las in pedidas.items():
        for respuesta, sha256 in las.items():
            ruta = destino / respuesta if sha256 else None
            if ruta is not None and huella(_leida(ruta)) == sha256:
                continue
            datos = traidas.get(respuesta, b"")
            if ruta is None or huella(datos) != sha256:
                malos.append(f"{respuesta}: falta o no tiene su huella")
            elif ruta.exists():
                malos.append(f"{respuesta}: la de aquí está dañada, y no se toca")
            else:
                escribe(ruta, datos)
                nuevas += 1
        antes = _leida(destino / nombre)
        if indices[nombre] != antes:
            escribe(destino / nombre, indices[nombre])
            lineas += indices[nombre].count(b"\n") - antes.count(b"\n")
    return nuevas, lineas, malos


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("destino", type=Path)
    parser.add_argument("--servidor", default=SERVIDOR)
    args = parser.parse_args(argv)
    try:
        nuevas, lineas, malos = copia(args.destino, por_ssh(args.servidor))
    except (OSError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        print(f"no se ha podido copiar: {error}", file=sys.stderr)
        return 1
    print(f"respuestas nuevas: {nuevas}; líneas nuevas: {lineas}; problemas: {len(malos)}")
    for malo in malos:
        print(f"  {malo}", file=sys.stderr)
    return 1 if malos else 0


if __name__ == "__main__":
    sys.exit(main())
