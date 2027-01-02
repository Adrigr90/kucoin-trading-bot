"""CI only: what ci/sombra.sh asks of what the capture kept, and of what it asked.

python3 ci/mira_sombra.py enteras <folder of the capture>
python3 ci/mira_sombra.py diaria <questions of one daily toma>"""

from __future__ import annotations

import gzip
import hashlib
import json
import sys
from pathlib import Path


def stop(why: str) -> None:
    sys.exit(f"FAIL: {why}")


def enteras(kept: Path) -> None:
    """Every toma that a line names is there with its fingerprint, and there is nothing else but
    the turn. It ends by saying how many there are, and which."""
    lines = [
        (index.parent, json.loads(line))
        for index in sorted(kept.glob("*/indice.jsonl"))
        for line in index.read_text(encoding="utf-8").splitlines()
    ]
    there = {p for p in kept.rglob("*") if p.is_file()}
    there -= {kept / ".turno", *kept.glob("*/indice.jsonl")}
    if there != {day / line["archivo"] for day, line in lines}:
        stop(f"the files are not those of the lines: {sorted(there)}")
    for day, line in lines:
        body = gzip.decompress((day / line["archivo"]).read_bytes())
        if hashlib.sha256(body).hexdigest() != line["sha256"]:
            stop(f"{line['archivo']} is not what its line says")
        said = [json.loads(x) for x in body.splitlines()]
        if (said[-1]["fin"], len(said) - 2) != (line["fin"], line["peticiones"]):
            stop(f"{line['archivo']} ends in another way: {line}")
        if (line["fin"], line["buenas"]) != ("entera", line["peticiones"]):
            stop(f"with everything well, not all came: {line}")
    print(len(lines), *(line["fuente"] for _, line in lines))


def diaria(asked: Path) -> None:
    """Three a second at most, and no book nor price until a minute after all that decides."""
    lines = [json.loads(x) for x in asked.read_text(encoding="utf-8").splitlines()]
    at, what = [x["at"] for x in lines], [x["que"] for x in lines]
    decides = ["instruments", "feeschedules", *["/trade/PF_"] * 5]
    pays = ["tickers", *["orderbook?symbol=PF_"] * 5]
    if len(what) != 13 or not all(a in b for a, b in zip(decides + pays, what, strict=True)):
        stop(f"it asked for something else: {what}")
    if at[7] - at[6] < 60:
        stop(f"a book was seen {at[7] - at[6]:.1f} s after the last candle")
    if min(b - a for a, b in zip(at, at[3:], strict=False)) < 1:
        stop("more than three questions in a second")
    print("ok")


{"enteras": enteras, "diaria": diaria}[sys.argv[1]](Path(sys.argv[2]))
