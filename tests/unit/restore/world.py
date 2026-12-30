"""A server in a temporary directory for the orchestrator of the restore (E4c-4a): copies
registered as ``kbot_backup`` registers them, an archive with its Parquet, the image of
``restauracion/`` and the restore area, and a runner that stands for systemd, ``age`` and
``kbot_restore``.

The copies are not real dumps and nothing is encrypted: ``age:`` before the plain bytes
stands for the encryption. What matters here is what ``root`` does with them: which bytes it
copies, what it authenticates, what it writes in the plan, and what it leaves behind. The
real dumps, the real ``age`` and the real cluster are in ``tests/db/test_restore.py``."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kbot.archive import archiver
from kbot.backup import local
from kbot.restore import executor, pedidos
from kbot.restore.orchestrator import Guard, Runner, Server

HOT = "caliente-20261204T090000Z"
GLOBALS = "globales-20261201T030000Z"
# Ten days with a generation, more than a sample loads, and 2026-11-22, excluded while the
# archive was stopped: without a generation, only its day copy brings it back (E4C4-01).
GENERATED = tuple(f"2026-11-{day:02d}" for day in range(12, 22))
DAYS = (*GENERATED, "2026-11-22")
GENERATIONS = {day: str(uuid.UUID(int=n + 1)) for n, day in enumerate(GENERATED)}
IDENTITY = "age1" + "q" * 58
REHEARSAL = "ensayo-20261205T040500Z"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encrypted(plain: bytes) -> bytes:
    return b"age:" + plain


def make_copy(
    directory: Path,
    name: str,
    clase: str,
    plain: bytes,
    encrypt: Callable[[bytes], bytes] = encrypted,
    **extra: Any,
) -> str:
    """A published copy and its entry of the register, as ``local._finish`` leaves them;
    ``encrypt`` stands for age, or is the real one. Returns the text of its manifest."""
    (directory / name).mkdir(parents=True)
    cipher = encrypt(plain)
    (directory / name / local.DUMP).write_bytes(cipher)
    manifest = {
        "formato": local.FORMAT,
        "nombre": name,
        "clase": clase,
        "instancia": "kucoin",
        "creada": "2026-12-04T09:00:00+00:00",
        "volcado": {
            "archivo": local.DUMP,
            "sha256_claro": sha256(plain),
            "bytes_claro": len(plain),
            "sha256_cifrado": sha256(cipher),
            "bytes_cifrado": len(cipher),
        },
        **extra,
    }
    text = json.dumps(manifest, indent=1, sort_keys=True) + "\n"
    (directory / name / local.MANIFEST).write_text(text, encoding="utf-8", newline="\n")
    entry = {
        "copia": name,
        "clase": clase,
        "creada": manifest["creada"],
        "sha256_claro": sha256(plain),
        "sha256_cifrado": sha256(cipher),
        "sha256_manifiesto": sha256(text.encode()),
    }
    with (directory / local.REGISTER).open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return text


def dependency(directory: Path, name: str) -> dict[str, Any]:
    manifest_bytes = (directory / name / local.MANIFEST).read_bytes()
    return {
        "copia": name,
        "objeto": f"dia/{name}/{local.DUMP}",
        "sha256": sha256((directory / name / local.DUMP).read_bytes()),
        "objeto_manifiesto": f"dia/{name}/{local.MANIFEST}",
        "sha256_manifiesto": sha256(manifest_bytes),
        "verificada": None,
    }


class World:
    def __init__(
        self, root: Path, free: int = 10**13, tables: tuple[str, ...] = tuple(archiver.TABLES)
    ) -> None:
        self.root = root
        self.free_bytes = free
        self.free_calls = 0
        self.fills = False  # the disk fills once the preparation writes on the volume
        self.starved: set[str] = set()  # the runs that saw the free space under the floor
        paths = pedidos.Paths(image=root / "imagen", restore=root / "restore")
        self.server = Server(
            paths=paths,
            backups=root / "copias",
            globals_dir=root / "copias" / "globales",
            rehearsal=root / "ensayo",
            archive=root / "archivo",
            keys=root / "claves",
            free=self.free,
        )
        for directory in (
            paths.uploads,
            paths.taken,
            paths.published,
            paths.states,
            paths.results,
            paths.inputs,
            paths.isolated,
            self.server.globals_dir,
            self.server.rehearsal,
            self.server.keys,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self.plain: dict[str, bytes] = {}
        self.manifests: dict[str, str] = {}
        self.parquet: dict[str, bytes] = {}  # sha256 -> bytes of every archived file
        for day, generation in GENERATIONS.items():
            directory = self.server.archive / "market" / day / f"g{generation}"
            directory.mkdir(parents=True)
            for table in tables:
                data = f"{day} {table} ".encode() * 40
                (directory / f"{table}.parquet").write_bytes(data)
                self.parquet[sha256(data)] = data
        for day in DAYS:
            self._copy(self.server.backups, f"dia-{day}", "dia_sellado", dia=day)
        self._copy(
            self.server.backups,
            HOT,
            "caliente",
            instantanea="2026-12-04T09:00:01+00:00",
            destinatarios=["age1principal", "age1recuperacion"],
            dias_excluidos=[
                {
                    "dia": day,
                    "generacion": GENERATIONS.get(day),
                    "copia_de_dia": dependency(self.server.backups, f"dia-{day}"),
                }
                for day in DAYS
            ],
        )
        self._copy(self.server.globals_dir, GLOBALS, "globales")

    def _copy(self, directory: Path, name: str, clase: str, **extra: Any) -> None:
        plain = f"the plain dump of {name}\n".encode() * 20
        self.plain[name] = plain
        self.manifests[name] = make_copy(directory, name, clase, plain, **extra)

    def free(self, path: Path) -> int:
        self.free_calls += 1
        if self.fills and any(self.server.paths.inputs.iterdir()):
            self.starved.update(p.name for p in self.server.paths.inputs.iterdir())
            return 0
        return self.free_bytes

    # -- what the PC does -------------------------------------------------------------------
    def upload(
        self,
        request_id: str,
        *,
        days: tuple[str, ...] = ("2026-11-21", "2026-11-22"),
        changed: str | None = None,
        extra: str | None = None,
        times: dict[str, str] | None = None,
        request: dict[str, Any] | None = None,
        publish: bool = True,
    ) -> Path:
        """As ``restaurar.ps1``: the plain dumps and the manifests into ``<id>.parcial/``,
        then ``pedido.json``, then that directory renamed. ``changed`` flips one bit of the
        dump of that copy, as a corrupted or forged upload would, and the request declares
        the changed bytes, so only the register can tell."""
        directory = self.server.paths.uploads / f"{request_id}.parcial"
        directory.mkdir()
        files = {}
        for name in (HOT, GLOBALS, *(f"dia-{d}" for d in days)):
            plain = bytearray(self.plain[name])
            if name == changed:
                plain[3] ^= 1
            (directory / f"{name}.volcado").write_bytes(bytes(plain))
            (directory / f"{name}.manifiesto.json").write_bytes(self.manifests[name].encode())
            files[f"{name}.volcado"] = sha256(bytes(plain))
            files[f"{name}.manifiesto.json"] = sha256(self.manifests[name].encode())
        body = {
            "formato": "kbot-pedido-1",
            "id": request_id,
            "caliente": HOT,
            "globales": GLOBALS,
            "copias_de_dia": [f"dia-{d}" for d in days],
            "archivos": files,
            "identidad": IDENTITY,
            "horas": times or {"inicio": datetime.now(UTC).isoformat()},
        }
        if request is not None:
            body = request
        (directory / "pedido.json").write_text(json.dumps(body), encoding="utf-8")
        if extra is not None:
            (directory / extra).write_bytes(b"x")
        if not publish:
            return directory
        return directory.rename(self.server.paths.uploads / request_id)

    # -- what kbot_backup does for the rehearsal ---------------------------------------------
    def rehearsal_copy(self) -> None:
        """The copy of the rehearsal: the days with a generation left out, the newest of them
        (2026-11-21) with a day copy of its own; 2026-11-22, the newest sealed day, inside."""
        directory = self.server.rehearsal
        newest = GENERATED[-1]
        self._copy(directory, f"dia-{newest}", "dia_sellado", dia=newest)
        self._copy(
            directory,
            REHEARSAL,
            "ensayo",
            instantanea="2026-12-05T04:05:01+00:00",
            destinatarios=["age1prueba", "age1prueba2"],
            dias_excluidos=[
                {
                    "dia": day,
                    "generacion": GENERATIONS[day],
                    "copia_de_dia": dependency(
                        directory if day == newest else self.server.backups, f"dia-{day}"
                    ),
                }
                for day in GENERATED
            ],
        )

    # -- R1: what reaches the restore is what the registers vouch for ------------------------
    def registered(self) -> tuple[set[str], set[str]]:
        plains, manifests = set(), set()
        for directory in (self.server.backups, self.server.globals_dir, self.server.rehearsal):
            for entry in local.register_entries(directory):
                plains.add(entry["sha256_claro"])
                manifests.add(entry["sha256_manifiesto"])
        return plains, manifests

    def authentication_problems(self, plan: dict[str, Any]) -> list[str]:
        plains, manifests = self.registered()
        dumps = [
            plan["caliente"]["volcado"],
            *(c["volcado"] for c in plan["copias_de_dia"].values()),
        ]
        if plan["globales"]:
            dumps.append(plan["globales"])
        listed = [plan["caliente"]["manifiesto"]]
        listed += [c["manifiesto"] for c in plan["copias_de_dia"].values()]
        problems = [
            f"R1: {path} is the file of kbot_sync"
            for path in map(Path, dumps + listed)
            if self.server.paths.uploads in path.parents
        ]
        problems += [
            f"R1: {dump.name} is not a registered plain dump"
            for dump in map(Path, dumps)
            if sha256(dump.read_bytes()) not in plains
        ]
        problems += [
            f"R1: {manifest.name} is not a registered manifest"
            for manifest in map(Path, listed)
            if sha256(manifest.read_bytes()) not in manifests
        ]
        for directory in map(Path, plan["parquet"].values()):
            if self.server.paths.inputs not in directory.parents:
                problems.append(f"R1: {directory} is not root's own copy")
            problems += [
                f"R1: {file} is not an archived file"
                for file in directory.iterdir()
                if sha256(file.read_bytes()) not in self.parquet
            ]
        return problems


class Cut(BaseException):
    """The server stops here: nothing of the process runs after it, not even ``except
    Exception``. The next boot recovers (``orchestrator.recover``)."""


class FakeRunner(Runner):
    """systemd, ``age`` and ``kbot_restore``, without them. ``claim`` is the state the
    restorer writes (by default what the plan allows); ``no_result`` leaves none; ``cut``
    stops the server before or after the restorer writes its result. What breaks a rule is
    kept in ``violations``: the orchestrator catches what the restore raises."""

    def __init__(self, world: World, claim: str | None = None, no_result: bool = False) -> None:
        self.world = world
        self.claim = claim
        self.no_result = no_result
        self.cut: str | None = None
        self.restored: list[str] = []
        self.completed: set[str] = set()  # the runs whose restorer said completa, by plan
        self.plans: list[dict[str, Any]] = []
        self.violations: list[str] = []
        self.orphans_stopped = 0

    def restore(self, request_id: str) -> int:
        paths = self.world.server.paths
        plan = json.loads((paths.inputs / request_id / executor.PLAN).read_text(encoding="utf-8"))
        self.violations += self.world.authentication_problems(plan)
        if request_id in self.world.starved:
            self.violations.append(f"R5: {request_id} restored after the floor was reached")
        if request_id in self.restored:
            self.violations.append(f"R6: {request_id} restored twice")
        self.restored.append(request_id)
        self.plans.append(plan)
        cluster = paths.isolated / "cluster"
        cluster.mkdir(exist_ok=True)
        (cluster / "base").write_bytes(b"restored rows, plain")
        if self.cut == "before the result":
            raise Cut
        if self.no_result:
            return 1
        estado = self.claim or ("parcial" if plan["muestra"] else "completa")
        manifest = json.loads(Path(plan["caliente"]["manifiesto"]).read_text(encoding="utf-8"))
        result = {
            "formato": "kbot-restauracion-1",
            "estado": estado,
            "parquet": sorted(plan["parquet"]),
            "bytes_cluster": 4096,
            "copia": {"nombre": "what kbot_restore says"},
            # What the ten steps report when they go well; by sample, it says so per day.
            "dias": {e["dia"]: {"estado": "cargado"} for e in manifest["dias_excluidos"]},
            "pasos": [{"paso": n, "estado": "bien"} for n in range(9)]
            + [{"paso": 9, "estado": "no_aplica"}],
        }
        (paths.isolated / f"{request_id}.json").write_text(json.dumps(result), encoding="utf-8")
        if estado == "completa" and not plan["muestra"]:
            self.completed.add(request_id)
        if self.cut == "after the result":
            raise Cut
        return 0

    def rehearsal_copy(self) -> int:
        self.world.rehearsal_copy()
        return 0

    def stop_orphans(self) -> None:
        self.orphans_stopped += 1

    def identities(self, directory: Path) -> tuple[Path, list[str]]:
        (directory / "principal.txt").write_text("AGE-SECRET-KEY-1TEST\n", encoding="utf-8")
        (directory / "recuperacion.txt").write_text("AGE-SECRET-KEY-1TEST\n", encoding="utf-8")
        return directory / "principal.txt", ["age1" + "p" * 58, "age1" + "r" * 58]

    def decrypt(self, identity: Path, encrypted: Path, out: Path, guard: Guard) -> None:
        guard.check()
        out.write_bytes(encrypted.read_bytes().removeprefix(b"age:"))
