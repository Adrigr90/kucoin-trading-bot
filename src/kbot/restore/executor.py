"""As ``kbot_restore``, in ``kbot-restaurar-ejecutar@<id>.service`` (02 §13.1, point 4,
E4c-4a, points 1 and 3).

* **A run** reads the plan that ``root`` wrote in ``entrada/<id>/plan.json`` after copying and
  authenticating every input (``kbot.restore.orchestrator``), runs the ten steps in a new
  isolated cluster and leaves its result in its own directory (``aislado/<id>.json``). It
  writes nothing else: ``root`` reads that result, checks it, confirms it and cleans.
* **The instance** ``sonda`` restores nothing. It probes, from the real unit, what the unit
  must hide and what it must leave (E4C4-08): no socket, data, copies or archive of
  production, no network, no other part of the SFTP chroot; its own taken inputs readable
  and not writable; its own directory writable. ``04_verificar.sh`` runs it."""

from __future__ import annotations

import json
import os
import re
import socket
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import psycopg

from kbot.core.instancia import INSTANCES
from kbot.restore import inputs, pedidos, politica, steps
from kbot.restore.cluster import Cluster

REPO = Path(__file__).resolve().parents[3]
PLAN = "plan.json"
PLAN_FORMAT = "kbot-plan-1"
REHEARSAL_ID = re.compile(r"ensayo-[0-9]{8}T[0-9]{6}Z")
PROBE_ID = "sonda"
PROBE_FILE = "prueba"
PRODUCTION_DSNS = tuple(
    f"{instance.dsn('kbot_restore')} connect_timeout=3" for instance in INSTANCES.values()
)
NETWORK = ("1.1.1.1", 443)
# Of every installation: a restore of one sees neither the other's nor its own.
HIDDEN = (
    Path("/run/postgresql"),
    *(
        instance.data / name
        for instance in INSTANCES.values()
        for name in (
            "postgresql",
            "backups",
            "archive",
            "ensayo",
            "subidas",
            "externo",
            "sftp/copias",
            "sftp/archivo",
            "sftp/desafios",
            "sftp/recibos",
            "sftp/restauracion/subidas",
            "sftp/restauracion/resultados",
            "restore/pedidos",
            "restore/resultados",
        )
    ),
)


def valid_id(request_id: str) -> bool:
    """The identifier of a request of the PC, of a rehearsal, or the probe: nothing else
    reaches the name of a unit or of a directory."""
    return bool(
        inputs.REQUEST_ID.fullmatch(request_id)
        or REHEARSAL_ID.fullmatch(request_id)
        or request_id == PROBE_ID
    )


def _json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not an object")
    return data


def inputs_from_plan(plan: Mapping[str, Any], repo: Path = REPO) -> steps.Inputs:
    """The inputs of the ten steps, as the plan of ``root`` names them. Every file it names
    is ``root``'s own copy, already authenticated. The roles, the role matrix and the
    catalog of the functions are those of the head of the hot copy (E4C4-31): those of the
    installed code for a copy of its head, those of the snapshot of an older head for an
    older one; a head without expectations stops the run here."""
    manifest = _json(Path(plan["caliente"]["manifiesto"]))
    policy = politica.for_manifest(manifest, repo)
    return steps.Inputs(
        kind=str(plan["tipo"]),
        hot=Path(plan["caliente"]["volcado"]),
        manifest=manifest,
        roles_sql=policy.roles_sql,
        catalog_json=policy.catalog_json,
        allowed_grants=policy.grants,
        attributes=policy.attributes,
        tolerated=policy.tolerated,
        login_roles=policy.login_roles,
        globals_sql=Path(plan["globales"]) if plan.get("globales") else None,
        day_copies={
            date.fromisoformat(day): steps.DayCopy(
                Path(copy["volcado"]), _json(Path(copy["manifiesto"]))
            )
            for day, copy in plan["copias_de_dia"].items()
        },
        parquet={generation: Path(path) for generation, path in plan["parquet"].items()},
        sample=bool(plan["muestra"]),
    )


def _write(path: Path, data: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, (json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n").encode())
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)


def execute(
    request_id: str,
    paths: pedidos.Paths | None = None,
    repo: Path = REPO,
    cluster: Cluster | None = None,
) -> dict[str, Any]:
    """The ten steps of one run, from its plan; the result goes to ``aislado/<id>.json``."""
    paths = paths or pedidos.Paths()
    try:
        plan = _json(paths.inputs / request_id / PLAN)
        if plan.get("formato") != PLAN_FORMAT or plan.get("id") != request_id:
            raise ValueError("not the plan of this run")
        found = inputs_from_plan(plan, repo)
    except (OSError, ValueError, KeyError, TypeError) as error:
        result: dict[str, Any] = {
            "formato": steps.RESULT_FORMAT,
            "estado": "fallida",
            "error": {"paso": "plan", "mensaje": f"{type(error).__name__}: {error}"},
        }
    else:
        work = paths.isolated / "trabajo"
        work.mkdir(mode=0o700, exist_ok=True)
        result = steps.run(cluster or Cluster(root=paths.isolated), found, work)
    _write(paths.isolated / f"{request_id}.json", result)
    return result


def probe(paths: pedidos.Paths | None = None) -> list[str]:
    """What the unit hides and what it leaves, seen from inside it (E4C4-08)."""
    paths = paths or pedidos.Paths()
    problems = []
    for path in HIDDEN:
        try:
            os.listdir(path)
        except OSError:
            continue
        problems.append(f"{path} is visible")
    for dsn in PRODUCTION_DSNS:
        try:
            with psycopg.connect(dsn):
                pass
        except psycopg.Error:
            continue
        problems.append("it connects to the database of production")
    try:
        socket.create_connection(NETWORK, timeout=3).close()
    except OSError:
        pass
    else:
        problems.append("it reaches the network")
    try:
        interfaces = sorted(os.listdir("/sys/class/net"))
    except OSError:
        interfaces = []
    if interfaces not in ([], ["lo"]):
        problems.append(f"it has network interfaces: {interfaces}")
    mine = paths.taken / PROBE_ID
    try:
        visible = sorted(os.listdir(paths.taken))
    except OSError as error:
        problems.append(f"it cannot see its own taken inputs ({error})")
    else:
        if visible != [PROBE_ID]:
            problems.append(f"it sees other taken requests: {visible}")
    try:
        (mine / PROBE_FILE).read_bytes()
    except OSError as error:
        problems.append(f"it cannot read its own taken inputs ({error})")
    for target, mode in ((mine / PROBE_FILE, "ab"), (mine / "nuevo", "xb")):
        try:
            with target.open(mode):
                pass
        except OSError:
            continue
        problems.append(f"it can write {target}")
    marker = paths.isolated / ".sonda"
    try:
        marker.write_bytes(b"")
        marker.unlink()
    except OSError as error:
        problems.append(f"it cannot write its own directory ({error})")
    return problems
