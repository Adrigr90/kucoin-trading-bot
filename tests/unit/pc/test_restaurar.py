"""tools/pc/restaurar.ps1 (02 §13.1, point 4, E4c-4a, point 4), with Windows PowerShell 5.1 on
the PC and PowerShell 7 in the CI, through the fake sftp and the fake age, against the real
orchestrator of the server on the server of tests/unit/restore/world.py: what the script
publishes is taken, authenticated against the register and restored (by the fake runner)
there, and the script reads the result back. The real sshd, sftp and age are in
tests/db/test_externo_e2e.py."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kbot.restore import inputs, orchestrator, pedidos
from tests.unit.pc.test_sincronizar import fake_sftp, powershell
from tests.unit.restore.world import HOT, FakeRunner, World

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tools" / "pc" / "restaurar.ps1"
FAKE_AGE = Path(__file__).with_name("fake_age.py")
PUBLIC = "age1" + "k" * 58


def _fake_age(folder: Path, program: str) -> Path:
    if sys.platform == "win32":
        wrapper = folder / f"{program}.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{FAKE_AGE}" {program} %*\r\n', encoding="utf-8")
    else:
        wrapper = folder / program
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_AGE}" {program} "$@"\n', encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


class Pc:
    """The owner's PC: its SD card with the key, its fixed folder and its sftp and age."""

    def __init__(self, tmp_path: Path, world: World) -> None:
        self.world = world
        self.tools = tmp_path / "herramientas"
        self.tools.mkdir()
        self.sd = tmp_path / "sd"
        self.sd.mkdir()
        self.identity = self.sd / "clave_principal.txt"
        self.identity.write_text(
            f"# created: 2026-11-10T10:00:00Z\n# public key: {PUBLIC}\nAGE-SECRET-KEY-1PRUEBA\n",
            encoding="utf-8",
        )
        self.folder = tmp_path / "pc" / "kbot-restauracion"
        self.log = tmp_path / "claves_leidas.txt"
        self.environment = dict(
            os.environ,
            FAKE_SFTP_COPIAS=str(world.server.backups),
            FAKE_SFTP_RESTAURACION=str(world.server.paths.image),
            FAKE_AGE_LOG=str(self.log),
        )
        self.command = [
            powershell(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT),
            "-Identidad",
            str(self.identity),
            "-Sftp",
            str(fake_sftp(self.tools)),
            "-Age",
            str(_fake_age(self.tools, "age")),
            "-AgeKeygen",
            str(_fake_age(self.tools, "age-keygen")),
            "-IntervaloSegundos",
            "1",
        ]

    def _arguments(self, extra: tuple[str, ...]) -> list[str]:
        """-Carpeta is the parent of the work folder, unless the test gives another one."""
        given = "-Carpeta" in extra
        return [*self.command, *(() if given else ("-Carpeta", str(self.folder.parent))), *extra]

    def start(self, *extra: str, **environment: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self._arguments(extra),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(self.environment, **environment),
        )

    def run(self, *extra: str, **environment: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._arguments(extra),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300,
            env=dict(self.environment, **environment),
        )


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "servidor")


def _published(world: World, timeout: float = 240) -> str:
    """The server side: waits for a request published by the PC."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        waiting = pedidos.pending(world.server.paths)
        if waiting:
            return waiting[0]
        time.sleep(0.2)
    raise AssertionError("the PC published no request")


def test_the_pc_publishes_a_request_that_the_server_restores_and_reads_its_result(
    tmp_path: Path, world: World
) -> None:
    pc = Pc(tmp_path, world)
    pc.folder.mkdir(parents=True)
    (pc.folder / ".kbot-restauracion").write_text("kbot restaurar.ps1", encoding="utf-8")
    (pc.folder / "caliente.volcado").write_bytes(b"plain, left by a cut run")
    process = pc.start("-EsperaMinutos", "5")
    try:
        request_id = _published(world)
        request = json.loads(
            (world.server.paths.uploads / request_id / "pedido.json").read_text(encoding="utf-8")
        )
        runner = FakeRunner(world)
        assert orchestrator.handle(world.server, runner, request_id) == "completa"
        output, _ = process.communicate(timeout=120)
    finally:
        process.kill()
    assert process.returncode == 0, output
    assert runner.violations == []
    assert "restauración anterior cortada" in output and "Resultado: completa" in output, output
    assert "Borrado del PC todo lo que estaba en claro" in output
    assert "Antigüedad de la copia al empezar" in output and "Tiempo total" in output
    assert not pc.folder.exists(), "nothing plain stays on the PC"
    assert request["caliente"] == HOT
    # The day excluded without a generation, which is also the newest one (E4C4-01).
    assert request["copias_de_dia"] == ["dia-2026-11-22"]
    assert request["identidad"] == PUBLIC
    assert set(request["horas"]) == {"inicio", "descargado", "descifrado", "subida"}
    keys = set(pc.log.read_text(encoding="utf-8").split())
    assert keys == {str(pc.identity)}, "the key is read from the SD, never from a copy"
    inputs.parse_request(json.dumps(request), request_id)  # what the server accepts


def test_without_a_mandatory_day_copy_it_warns_that_it_can_only_be_partial(
    tmp_path: Path, world: World
) -> None:
    pc = Pc(tmp_path, world)
    # The day copy that the hot copy pins for its day without generation is not there.
    (world.server.backups / "dia-2026-11-22").rename(world.server.backups / ".fuera")
    done = pc.run("-EsperaMinutos", "0")
    assert done.returncode == 1, done.stdout  # no result: nobody serves it in this test
    assert "solo podrá ser parcial" in done.stdout, done.stdout
    [request_id] = pedidos.pending(world.server.paths)
    request = json.loads(
        (world.server.paths.uploads / request_id / "pedido.json").read_text(encoding="utf-8")
    )
    assert request["copias_de_dia"] == []
    assert not pc.folder.exists()


@pytest.mark.parametrize("fault", ["a key that does not decrypt", "a connection cut uploading"])
def test_a_failure_leaves_nothing_plain_on_the_pc_and_publishes_nothing(
    tmp_path: Path, world: World, fault: str
) -> None:
    pc = Pc(tmp_path, world)
    if fault == "a key that does not decrypt":
        done = pc.run(FAKE_AGE_FAIL="1")
        assert "no pudo descifrar" in done.stdout + done.stderr
    else:
        done = pc.run(FAKE_SFTP_CUT_AT_PUT="2")
        assert "sftp falló" in done.stdout + done.stderr
    assert done.returncode != 0
    assert "Borrado del PC todo lo que estaba en claro" in done.stdout, done.stdout
    assert not pc.folder.exists()
    assert pedidos.pending(world.server.paths) == [], "a request is published whole or not at all"


def test_a_copy_that_does_not_match_its_register_is_never_used(
    tmp_path: Path, world: World
) -> None:
    pc = Pc(tmp_path, world)
    dump = world.server.backups / HOT / "volcado.age"
    dump.write_bytes(dump.read_bytes() + b"x")
    done = pc.run()
    assert done.returncode != 0
    assert f"La copia cifrada {HOT} no coincide con su SHA-256" in done.stdout + done.stderr
    assert pedidos.pending(world.server.paths) == []


def _tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("where", ["the folder of the key", "a folder above the key"])
def test_a_work_folder_that_holds_the_key_is_refused_and_nothing_is_touched(
    tmp_path: Path, world: World, where: str
) -> None:
    """E4C4-12: -Carpeta pointing at the SD, or above it, removes nothing: neither the key
    nor anything beside it, and not even a work folder of the script found there."""
    pc = Pc(tmp_path, world)
    (pc.sd / "otro.txt").write_text("de otra cosa", encoding="utf-8")
    leftover = pc.sd / "kbot-restauracion"
    leftover.mkdir()
    (leftover / ".kbot-restauracion").write_text("kbot restaurar.ps1", encoding="utf-8")
    before = _tree(tmp_path)
    base = pc.sd if where == "the folder of the key" else tmp_path
    done = pc.run("-Carpeta", str(base))
    assert done.returncode != 0
    assert "contiene la clave" in done.stdout + done.stderr, done.stdout + done.stderr
    assert _tree(tmp_path) == before, "nothing removed nor written"
    assert pedidos.pending(world.server.paths) == []


def test_a_work_folder_that_is_not_of_the_script_is_left_as_it_is(
    tmp_path: Path, world: World
) -> None:
    pc = Pc(tmp_path, world)
    foreign = tmp_path / "ajena"
    (foreign / "kbot-restauracion").mkdir(parents=True)
    (foreign / "kbot-restauracion" / "mio.txt").write_text("de otra cosa", encoding="utf-8")
    (foreign / "mas.txt").write_text("de otra cosa", encoding="utf-8")
    before = _tree(foreign)
    done = pc.run("-Carpeta", str(foreign))
    assert done.returncode != 0
    assert "no es de este guion" in done.stdout + done.stderr, done.stdout + done.stderr
    assert _tree(foreign) == before
    assert pedidos.pending(world.server.paths) == []


def test_the_script_is_saved_as_utf8_with_a_bom() -> None:
    data = SCRIPT.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf"), "UTF-8 with a BOM (E4C3-34)"
    assert data.count(b"\xef\xbb\xbf") == 1
    data[3:].decode("utf-8")


def test_no_variable_of_the_script_takes_the_name_of_a_parameter() -> None:
    """As in sincronizar.ps1: variables of PowerShell ignore case, and a ``$clave`` would
    replace the key of the sftp."""
    text = SCRIPT.read_text(encoding="utf-8-sig")
    block = re.search(r"\nparam\((.*?)\n\)\n", text, flags=re.DOTALL)
    assert block is not None
    parameters = {name.lower() for name in re.findall(r"\$(\w+)", block.group(1))}
    assert {"clave", "identidad", "sftp", "carpeta"} <= parameters
    assigned = re.findall(
        r"\$(\w+)\s*=(?!=)|foreach\s*\(\s*\$(\w+)\s+in\b|for\s*\(\s*\$(\w+)\s*=",
        text[block.end() :],
        flags=re.IGNORECASE,
    )
    names = {name.lower() for group in assigned for name in group if name}
    filled_by_the_script = {"sftp", "sftpwindows", "carpeta"}
    assert (names & parameters) - filled_by_the_script == set()
