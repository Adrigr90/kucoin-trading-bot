"""``python -m kbot.restore pedidos|ensayo|limpieza|comprobar``, as ``root``, and
``python -m kbot.restore ejecutar <id>``, as ``kbot_restore`` (02 §13.1, point 4, E4c-4a).

* ``pedidos``: the requests of the PC (``kbot-restaurar.service``, started by its ``.path``);
* ``ensayo``: the monthly rehearsal (``kbot-ensayo.service``); it fails unless it ends
  ``parcial``, which is what a restore by sample ends when everything goes well;
* ``limpieza``: the sanitizing at every boot and every hour;
* ``comprobar``: for ``04_verificar.sh``, the newest rehearsal; with ``--desde`` and ``--cabeza``,
  that it is the one that an installation has just asked for;
* ``ejecutar <id>``: one run in its own unit; ``ejecutar sonda`` probes the isolation of that
  unit, from inside it."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime

from kbot.restore import executor, orchestrator


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kbot.restore")
    parser.add_argument(
        "command", choices=("pedidos", "ensayo", "limpieza", "comprobar", "ejecutar")
    )
    parser.add_argument("id", nargs="?", help="ejecutar: the request, the rehearsal or sonda")
    parser.add_argument("--desde", type=int, help="comprobar: not of before, in Unix seconds")
    parser.add_argument("--cabeza", help="comprobar: the head of the base that was restored")
    arguments = parser.parse_args(argv)
    if arguments.command == "ejecutar":
        if not arguments.id or not executor.valid_id(arguments.id):
            parser.error("ejecutar needs the identifier of a request, of a rehearsal, or sonda")
        if arguments.id == executor.PROBE_ID:
            problems = executor.probe()
            for problem in problems:
                print(f"FAIL {problem}")
            if not problems:
                print("OK   kbot_restore, from its own unit: isolated, and it reads its inputs")
            return 1 if problems else 0
        result = executor.execute(arguments.id)
        print(
            json.dumps(
                {"id": arguments.id, "estado": result.get("estado"), "error": result.get("error")}
            )
        )
        return 0
    server, runner = orchestrator.Server(), orchestrator.Runner()
    if arguments.command == "pedidos":
        for line in orchestrator.serve(server, runner):
            print(line)
        return 0
    if arguments.command == "ensayo":
        result = orchestrator.rehearse(server, runner)
        print(
            json.dumps(
                {"id": result["id"], "estado": result["estado"], "error": result.get("error")}
            )
        )
        return 0 if result["estado"] == "parcial" else 1
    if arguments.command == "limpieza":
        for line in orchestrator.clean_up(server, runner):
            print(line)
        return 0
    since = None if arguments.desde is None else datetime.fromtimestamp(arguments.desde, UTC)
    problems = orchestrator.last_rehearsal(server, since=since, head=arguments.cabeza)
    for problem in problems:
        print(f"FAIL {problem}")
    if not problems:
        print("OK   the newest rehearsal ended parcial, less than 35 days ago")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
