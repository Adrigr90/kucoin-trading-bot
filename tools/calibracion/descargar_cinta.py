"""It downloads once the public trade tape of KuCoin Futures and keeps its summary (``02``
§6.11.13): the only network of the rule B, so that the calibration needs none.

* **What it asks for:** a file per contract of the universe and whole day of the development
  with some eligible minute of it, with or without candles; any other day is refused.
* **What it keeps:** in which minutes of the day there was some trade, or why that is not
  known. The files are not kept: their address, size and MD5 are.
* **It goes on where it stopped:** each day is noted as it ends, and an error of the network,
  which is not an answer, stops the program instead of leaving a day without its tape.

Use, from a clean checkout (its commit goes in the summary)::

    python -m tools.calibracion.descargar_cinta --extraccion <carpeta> --captura <carpeta> \\
        --salida <archivo.json>
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock
from pathlib import Path
from typing import Any, Final

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv

from kbot.strategies.version import NoVersion, repository_commit
from tools.calibracion import cinta
from tools.calibracion.desarrollo import SOURCE
from tools.calibracion.lector import VENTANAS

COLUMNAS: Final = {
    "trade_id": pa.string(),
    "trade_time": pa.int64(),
    "price": pa.float64(),
    "size": pa.float64(),
    "side": pa.string(),
}
INTENTOS: Final = 6
A_LA_VEZ: Final = 4
MINUTE: Final = timedelta(minutes=1)

Bajar = Callable[[str], bytes | None]  # None: KuCoin says that there is no such file


class SinRed(Exception):
    """KuCoin did not answer: it is not known whether there is a tape. It is run again later."""


def bajar(url: str) -> bytes | None:
    """The body of ``url``, or ``None`` if KuCoin says that it does not exist."""
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})  # noqa: S310
    for attempt in range(INTENTOS):
        if attempt:
            time.sleep(2**attempt)
        try:
            with urllib.request.urlopen(request, timeout=60) as answer:  # noqa: S310
                return bytes(answer.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            reason: Exception = error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            reason = error
    raise SinRed(f"{url}: {reason!r}")


def minutos(body: bytes, dia: date) -> tuple[int, set[int]]:
    """How many trades a file has, and in which minutes of its day. ``ValueError`` if a row does
    not read; ``LookupError`` if a trade is of another day."""
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as packed:
            (name,) = packed.namelist()
            text = packed.read(name)
        table = pacsv.read_csv(
            io.BytesIO(text),
            convert_options=pacsv.ConvertOptions(
                column_types=COLUMNAS, null_values=[], strings_can_be_null=False
            ),
        )
    except (zipfile.BadZipFile, zlib.error, ValueError, OSError, RuntimeError) as error:
        raise ValueError(f"unreadable: {error}") from error
    if table.column_names != list(COLUMNAS):
        raise ValueError(f"other columns: {table.column_names}")
    if not table.num_rows:
        return 0, set()
    # some files bring part of their rows in capitals
    sides = pc.is_in(pc.utf8_lower(table["side"]), value_set=pa.array(["buy", "sell"]))
    numbers = [
        pc.and_(pc.is_finite(table[name]), pc.greater(table[name], 0)) for name in ("price", "size")
    ]
    named = pc.not_equal(pc.utf8_trim_whitespace(table["trade_id"]), "")  # F4E4-27
    if not all(pc.all(good).as_py() for good in (named, sides, *numbers)):
        raise ValueError("a trade without its identifier, its price, its size or its side")
    opening = int(datetime.combine(dia, clock(), UTC).timestamp() * 1000)
    since = pc.subtract(table["trade_time"], opening)
    if pc.min(since).as_py() < 0 or pc.max(since).as_py() >= cinta.DIA * 60_000:
        raise LookupError("a trade of another day")
    return table.num_rows, set(pc.unique(pc.divide(since, 60_000)).to_pylist())


def un_dia(contrato: str, dia: date, get: Bajar) -> dict[str, Any]:
    """The entry of a contract and day in the summary."""
    url = cinta.direccion(contrato, dia)
    entry: dict[str, Any] = dict.fromkeys(
        ("bytes", "md5_publicado", "md5", "operaciones", "mapa", "causa")
    )
    entry["url"] = url
    body = get(url)
    if body is None:
        return entry | {"causa": "sin_archivo"}
    entry |= {"bytes": len(body), "md5": hashlib.md5(body, usedforsecurity=False).hexdigest()}
    said = (get(f"{url}.CHECKSUM") or b"").decode("ascii", "replace").lower().split()
    if not said or not cinta.MD5.fullmatch(said[0]):
        return entry | {"causa": "sin_suma"}
    entry["md5_publicado"] = said[0]
    if said[0] != entry["md5"]:
        return entry | {"causa": "suma_distinta"}
    try:
        trades, found = minutos(body, dia)
    except LookupError:
        return entry | {"causa": "de_otro_dia"}
    except ValueError:
        return entry | {"causa": "fila_ilegible"}
    return entry | {"operaciones": trades, "mapa": cinta.mapa(found)}


def dias_de(apertura: datetime | None) -> list[date]:
    """The whole days of the development with some minute since the opening of a contract."""
    window = VENTANAS[SOURCE]
    out = []
    day = window.inicio
    while day + cinta.DAY <= window.fin:
        if apertura is None or day + cinta.DAY - MINUTE >= apertura:
            out.append(day.date())
        day += cinta.DAY
    return out


def _ahora() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def descargar(
    aperturas: Mapping[str, datetime | None],
    commit: str,
    salida: Path,
    get: Bajar = bajar,
    now: Callable[[], str] = _ahora,
    dias: Callable[[datetime | None], Sequence[date]] = dias_de,
) -> Path:
    """The summary of the tape of each contract, written once and whole. What was already
    noted by the same code is not asked for again."""
    if salida.exists():
        raise FileExistsError(f"ya existe, y un resumen se escribe una sola vez: {salida}")
    notes = salida.with_suffix(".parcial.jsonl")
    head = {"formato": cinta.FORMATO, "commit": commit, "contratos": sorted(aperturas)}
    done: dict[tuple[str, date], dict[str, Any]] = {}
    if notes.exists():
        first, *lines = notes.read_text("utf-8").splitlines(keepends=True)
        if json.loads(first) != head:
            raise FileExistsError(f"lo ya descargado es de otro código o contratos: {notes}")
        for line in lines:
            if line.endswith("\n"):  # the last one may have been cut
                contrato, dia, entry = json.loads(line)
                done[(contrato, date.fromisoformat(dia))] = entry
    wanted = [(c, dia) for c, opened in sorted(aperturas.items()) for dia in dias(opened)]
    window = VENTANAS[SOURCE]
    for contrato, dia in wanted:
        opening = datetime.combine(dia, clock(), UTC)
        if not (window.inicio <= opening and opening + cinta.DAY <= window.fin):
            raise ValueError(f"{contrato} {dia}: no es un día entero del desarrollo")
    salida.parent.mkdir(parents=True, exist_ok=True)
    whole = salida.with_suffix(".tmp")
    whole.write_text(
        "".join(
            json.dumps(line) + "\n"
            for line in (head, *([c, dia.isoformat(), entry] for (c, dia), entry in done.items()))
        ),
        encoding="utf-8",
        newline="\n",
    )
    whole.replace(notes)
    with (
        notes.open("a", encoding="utf-8", newline="\n") as noted,
        ThreadPoolExecutor(A_LA_VEZ) as pool,
    ):
        pending = {
            pool.submit(un_dia, contrato, dia, get): (contrato, dia)
            for contrato, dia in wanted
            if (contrato, dia) not in done
        }
        try:
            for job in as_completed(pending):
                contrato, dia = pending[job]
                done[(contrato, dia)] = job.result()
                noted.write(json.dumps([contrato, dia.isoformat(), done[(contrato, dia)]]) + "\n")
                noted.flush()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)
            raise
    summary = {
        "formato": cinta.FORMATO,
        "ventana": {"inicio": window.inicio.isoformat(), "fin": window.fin.isoformat()},
        "contratos": sorted(aperturas),
        "descarga": now(),
        "commit": commit,
        "dias": {
            contrato: {dia.isoformat(): done[(contrato, dia)] for c, dia in wanted if c == contrato}
            for contrato in aperturas
        },
    }
    whole.write_text(
        json.dumps(summary, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    cinta.leer(whole)  # what it writes is read back before it has its name
    whole.replace(salida)
    notes.unlink()
    return salida


def main(argv: Sequence[str] | None = None) -> int:
    from tools import calibrar_riesgo as calibrador  # its inputs, read as the calibration does
    from tools.calibracion import comisiones

    parser = argparse.ArgumentParser(description="La cinta pública de operaciones de Futures")
    parser.add_argument("--extraccion", type=Path, required=True)
    parser.add_argument("--captura", type=Path, required=True)
    parser.add_argument("--salida", type=Path, required=True)
    parser.add_argument("--repositorio", type=Path, default=Path())
    arguments = parser.parse_args(argv)
    try:
        commit = repository_commit(arguments.repositorio)
        members = calibrador.universe(arguments.extraccion)
        captured = comisiones.instruments(arguments.captura, set(members))
        meta = calibrador.metadata(arguments.extraccion, captured, members)
        contracts = {s: meta.opened.get((m, s)) for m, s in members if m == "FUTURES"}
        out = descargar(contracts, commit, arguments.salida)
    except NoVersion as error:
        print(f"sin versión no hay descarga: {error}", file=sys.stderr)
        return 2
    except (SinRed, FileExistsError, calibrador.EntradaNoValida) as error:
        print(f"la descarga se detiene: {error}", file=sys.stderr)
        return 4
    print(out.as_posix())
    return 0


if __name__ == "__main__":
    sys.exit(main())
