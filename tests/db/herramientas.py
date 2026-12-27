"""Every tool that opens the base of its installation, each with its role, against the one that it
is given (02 §7.11.9, KI1). ``test_instancia_db.py`` runs it as a process of its own for each
``KBOT_INSTANCIA``, which is read once, when a tool starts. It prints how each one ended."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HOST, PORT, DATABASE, KEYS = sys.argv[1:]


def dsn(role: str) -> str:
    return f"host={HOST} port={PORT} dbname={DATABASE} user={role} connect_timeout=10"


os.environ |= {
    "KBOT_ARCHIVE_DSN": dsn("kbot_archive"),
    "KBOT_ADMIN_DSN": dsn("postgres"),
}

from kbot.archive import __main__ as archive  # noqa: E402
from kbot.archive import retirada  # noqa: E402
from kbot.backup import local  # noqa: E402
from kbot.db import conexion  # noqa: E402
from kbot.ops import estadisticas, pgcheck  # noqa: E402
from kbot.upload.borrados import PgAuthority  # noqa: E402


def tools(work: Path) -> dict[str, Callable[[], object]]:
    now, day = datetime.now(UTC), date(2020, 1, 1)
    root, copies, keys, backup = work / "archive", work / "copies", Path(KEYS), dsn("kbot_backup")
    (root / "market").mkdir(parents=True)
    copies.mkdir()
    authority = PgAuthority(dsn("kbot_upload"))
    here = PgAuthority(backup, "servidor")
    found: dict[str, Callable[[], object]] = {
        f"archive {step}": lambda step=step: archive.main([step, "--root", str(root)])  # type: ignore[misc]
        for step in ("prepare", "seal", "verify", "check", "archive")
    }
    found |= {
        "backup hot": lambda: local.hot_copy(copies, keys, now=now, dsn=backup),
        "backup previa": lambda: local.previa_copy(copies, keys, now=now, dsn=backup),
        "backup day": lambda: local.sealed_day_copy(copies, keys, day, now=now, dsn=backup),
        "backup rehearsal": lambda: local.rehearsal_copy(
            copies, keys, now=now, production=copies, dsn=backup
        ),
        "backup globals": lambda: local.globals_copy(copies, keys, now=now, dsn=dsn("postgres")),
        "backup eligible": lambda: local.eligible_days(backup),
        "backup knowledge": lambda: local.server_knowledge(backup),
        "backup pending": lambda: local.pending_sealed_days(copies, set(), backup),
        "backup begin": lambda: local.begin_run(backup, "caliente-20200101T000000Z"),
        "backup end": lambda: local.end_run(backup, 0, "fallida", []),
        "server deletions": here.pending,
        "upload pending": authority.pending,
        "upload authorize": lambda: authority.authorize(day, ["a"], ["b"], [str(uuid.uuid4())], 1),
        "statistics": lambda: estadisticas.main(["actualizar"]),
        "statistics check": lambda: estadisticas.main(["comprobar"]),
        "pgcheck": lambda: pgcheck.main(["--repo", str(ROOT), "--allow-map"]),
    }
    # without its entry, which needs the users of the server; so has the external disk's
    found["retire"] = lambda: retirada.retire(
        lambda: conexion.connect(dsn("kbot_retire"), autocommit=True),
        recipients=frozenset(),
        owner=0,
        group=0,
    )
    return found


def main() -> None:
    ended = {}
    with tempfile.TemporaryDirectory() as work, contextlib.redirect_stdout(io.StringIO()):
        for name, tool in tools(Path(work)).items():
            try:
                tool()
                ended[name] = ""
            except (Exception, SystemExit) as error:
                ended[name] = f"{type(error).__name__}: {error}"
    print(json.dumps(ended))


if __name__ == "__main__":
    main()
