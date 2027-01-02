"""CI only: what has come out of the reader of the closed history (02 §12.9.3: SB3), for
ci/lector.sh. As root, with the journal of its units in the standard input:

    python3 ci/mira_lector.py <folder of the history> <folder of the decisions>

It ends by saying which days and which weeks are decided."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path


def stop(why: str) -> None:
    sys.exit(f"FAIL: {why}")


def main(past: Path, decided: Path) -> None:
    said = json.loads((past / "reserva.json").read_bytes())
    if said["estado"] != "completada" or said["contratos"] != 5 or said["intento"] != 1:
        stop(f"the history is not whole: {said}")
    if sorted(x.name for x in past.iterdir()) != [".turno", "historia.jsonl.gz", "reserva.json"]:
        stop(f"there is something else with it: {sorted(past.iterdir())}")
    history = [
        json.loads(x)
        for x in gzip.decompress((past / "historia.jsonl.gz").read_bytes()).splitlines()
    ]
    secret = {number.partition(".")[2] for x in history[1:] for v in x["velas"] for number in v[1:]}
    if len(secret) < 5 * 3 * 250 or any(len(x) != 12 for x in secret):
        stop(f"these are not the numbers of Kraken: {len(secret)}")
    if {v[0] for x in history[1:] for v in x["velas"]} - {
        x for x in _dates(said["desde"], said["hasta"])
    }:
        stop("there are days that the reservation does not tell")
    out = sys.stdin.read()
    days, weeks = list[str](), list[str]()
    for file in sorted(decided.rglob("*")):
        if not file.is_file():
            continue
        text = file.read_bytes()
        if file.suffix == ".gz":
            text = gzip.decompress(text)
            lines = [json.loads(x) for x in text.splitlines()]
            days += [x["dia"] for x in lines if "dia" in x]
            weeks += [x["lunes"] for x in lines if "lunes" in x]
            weights = [x["pesos"] for x in lines if "dia" in x]
            if not all(x and all(0 < float(w) <= 1 for w in x.values()) for x in weights):
                stop(f"a day without weights: {weights}")
        out += text.decode()
    if seen := [x for x in secret if x in out]:
        stop(f"{len(seen)} numbers of the history have come out")
    print(*days, "|", *weeks)


def _dates(since: str, until: str) -> list[str]:
    from datetime import date, timedelta

    first, last = date.fromisoformat(since), date.fromisoformat(until)
    return [(first + timedelta(days=n)).isoformat() for n in range((last - first).days + 1)]


main(Path(sys.argv[1]), Path(sys.argv[2]))
