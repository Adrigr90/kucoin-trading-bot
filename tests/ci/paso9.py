"""The units that the step 9 of ``11_kraken.sh`` starts, over a bucket in memory that is kept in a
file between one and the next: ``python paso9.py <directory> <unit>``. The upload is the real one,
with the cadence of the server; what the unit would find is in ``<directory>``."""

from __future__ import annotations

import dataclasses
import json
import pickle
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from kbot.core.instancia import INSTANCES  # noqa: E402
from kbot.upload import __main__ as upload  # noqa: E402
from kbot.upload import service, turno  # noqa: E402
from kbot.upload.budget import RequestBudget  # noqa: E402
from kbot.upload.state import COUNTER  # noqa: E402
from kbot.upload.store import CountedStore  # noqa: E402
from tests.unit.upload.support import (  # noqa: E402
    Clock,
    FakeDeletions,
    FakeObjectStorage,
    counter,
    hot_name,
    publish,
)


def main(root: Path, unit: str) -> int:
    now = datetime.fromtimestamp(int((root / "ahora").read_text(encoding="utf-8")), UTC)
    own, other = root / "kraken", root / "kucoin"
    kept = root / "cubo"
    with (root / "unidades").open("a", encoding="utf-8") as log:
        log.write(f"{now:%H:%M} {unit}\n")
    if not kept.exists():
        for data in (own, other):
            (data / "backups" / "globales").mkdir(parents=True, exist_ok=True)
            (data / "subidas").mkdir(exist_ok=True)
            counter(data / "subidas")
        kept.write_bytes(pickle.dumps(FakeObjectStorage()))
    if unit == "kbot-backup-kraken.service":
        publish(own / "backups", hot_name(now), f"{now}".encode())
        return 0
    if unit != "kbot-upload-kraken.service":
        return 0
    if now.hour in json.loads((root / "aplazadas").read_text(encoding="utf-8")):
        upload._defer(own / "subidas", "another one has the turn")
        return 0
    clock = Clock(now)
    storage = pickle.loads(kept.read_bytes())  # noqa: S301 - its own file
    storage.clock = clock
    turn = turno.Turn(
        now.replace(minute=0, second=0),
        clock,
        dataclasses.replace(INSTANCES["kucoin"], data=other),
    )
    budget = RequestBudget(own / "subidas" / COUNTER, clock=clock)
    report = service.Uploader(
        CountedStore(storage, budget, turn.before_put),
        deletions=FakeDeletions(),
        backups=own / "backups",
        globals_dir=own / "backups" / "globales",
        directory=own / "subidas",
        clock=clock,
        turn=turn,
    ).run()
    kept.write_bytes(pickle.dumps(storage))
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), sys.argv[2]))
