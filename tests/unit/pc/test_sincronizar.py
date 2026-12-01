"""tools/pc/sincronizar.ps1 against the real verifier, through a fake sftp (fake_sftp.py),
without a server and without root: with Windows PowerShell 5.1 on the owner's PC, the one the
owner runs, and with pwsh elsewhere, as in the CI. The real sshd and the chroot are tried by
tests/db/test_externo_e2e.py (02 §13.1, point 4, E4c-3, point 7)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from kbot.backup import local
from kbot.upload import durable
from tests.unit.archive.test_externo import GENERATION, Setup
from tests.unit.upload.support import publish

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "tools" / "pc" / "sincronizar.ps1"
FAKE = Path(__file__).with_name("fake_sftp.py")


def powershell() -> str:
    found = shutil.which("powershell.exe" if sys.platform == "win32" else "pwsh")
    if found is None:
        if os.environ.get("KBOT_CI"):
            pytest.fail("pwsh is required in the CI")
        pytest.skip("no PowerShell on this machine")
    return found


def fake_sftp(folder: Path) -> Path:
    if sys.platform == "win32":
        wrapper = folder / "sftp.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{FAKE}" %*\r\n', encoding="utf-8")
    else:
        wrapper = folder / "sftp"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def test_three_visits_through_a_fake_sftp_verify_and_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shell = powershell()
    s = Setup(tmp_path / "servidor")
    day = publish(s.copies, "dia-2026-11-22", b"day copy")
    identity = {
        "copia": day.path.name,
        "sha256": day.manifest["volcado"]["sha256_cifrado"],
        "sha256_manifiesto": local.sha256_file(day.path / local.MANIFEST),
    }
    hot = publish(
        s.copies,
        "caliente-20261127T004000Z",
        b"hot copy",
        dias_excluidos=[{"dia": "2026-11-22", "copia_de_dia": identity, "generacion": GENERATION}],
    )
    disk = tmp_path / "disco"
    sftp = fake_sftp(tmp_path)
    environment = dict(
        os.environ,
        FAKE_SFTP_COPIAS=str(s.copies),
        FAKE_SFTP_ARCHIVO=str(s.root),
        FAKE_SFTP_DESAFIOS=str(s.base / "publico"),
        FAKE_SFTP_RECIBOS=str(s.receipts),
    )

    def visit(
        *extra: str, cut: str = "0", cut_put: str = "0", fail_get: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(SCRIPT),
                "-Destino",
                str(disk),
                "-Sftp",
                str(sftp),
                *extra,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300,
            env=dict(
                environment,
                FAKE_SFTP_CUT_AT_RM=cut,
                FAKE_SFTP_CUT_AT_PUT=cut_put,
                FAKE_SFTP_FAIL_GET=fail_get,
            ),
        )

    s.run()
    first = visit("-Inicializar")
    assert first.returncode == 0, first.stdout + first.stderr
    report = s.run()
    assert report.accepted == [GENERATION] and report.points == [hot.path.name], report

    # E4C3-11: the cache and the state of the disk cut, as by an unplugged disk.
    (disk / ".kbot-huellas.json").write_text('{"archivo/x": {"sel', encoding="utf-8")
    (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
    second = visit()
    assert second.returncode == 0, second.stdout + second.stderr
    assert "respondidos: 1." in second.stdout, second.stdout
    assert second.stdout.count("no se puede leer") == 2, second.stdout
    report = s.run()
    assert report.verified == [GENERATION], report

    marker = disk.joinpath(".kbot-disco").read_text(encoding="utf-8").strip()
    observation = s.receipts / f"recibo_punto_{marker}.json"

    def receipts() -> list[str]:
        return sorted(p.name for p in s.receipts.iterdir())

    def point() -> object:
        return s.state()["discos"][marker]["punto"]

    # E4C3-09 and E4C3-17: the PC deletes what the server processed exactly as this disk sent
    # it, also when the connection is cut before the first deletion and after it.
    pending = receipts()
    assert len(pending) == 4, pending  # the receipt, the answer, the point, the closed request
    before = visit(cut="1")
    assert before.returncode != 0 and receipts() == pending, before.stdout + before.stderr
    after = visit(cut="2")
    assert after.returncode != 0 and len(receipts()) == 3, after.stdout + after.stderr
    third = visit()
    assert third.returncode == 0, third.stdout + third.stderr
    assert receipts() == [observation.name, f"resincronizar_{marker}.json"]
    s.run()
    assert point() == {"copia": hot.path.name, "hora": "2026-11-27T00:40:00+00:00"}

    # E4C3-16: the server accepted that observation, but its discos.json fell behind. The next
    # visit is cut inside the put of its observation, after the target is emptied: the
    # observation file keeps the last one whole, because it goes up under a temporary name.
    old = observation.read_bytes()
    (s.base / "publico" / "discos.json").write_text("{}", encoding="utf-8")
    cut_put = visit(cut_put="2")  # the first put is the closed request, the second the observation
    assert cut_put.returncode != 0, cut_put.stdout + cut_put.stderr
    assert observation.read_bytes() == old
    assert [p.name for p in s.receipts.glob(".subiendo-*")] == [f".subiendo-{observation.name}"]
    # Then the disk loses its state and its only complete hot copy, gone from the server
    # too. The number comes back from the disk's own file on the server, not from the clock:
    # the old one plus one. The point goes, and the old observation sent again is refused.
    (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
    shutil.rmtree(disk / "copias" / hot.path.name)
    shutil.rmtree(hot.path)  # local retention took it; its register stays
    fourth = visit()
    assert fourth.returncode == 0, fourth.stdout + fourth.stderr
    assert "ninguna copia caliente completa" in fourth.stdout, fourth.stdout
    assert not list(s.receipts.glob(".subiendo-*"))  # the half-sent file is cleaned up
    number = json.loads(old)["secuencia"] + 1
    assert json.loads(observation.read_text("utf-8"))["secuencia"] == number
    s.run()
    assert point() is None
    observation.write_bytes(old)
    assert any("not newer" in r for r in s.run().rejected)
    assert point() is None

    # Residual of E4C3-16 (fifth review). A new hot copy gives the disk a point again.
    h2 = publish(
        s.copies,
        "caliente-20261128T004000Z",
        b"hot copy 2",
        dias_excluidos=[{"dia": "2026-11-22", "copia_de_dia": identity, "generacion": GENERATION}],
    )
    regained = visit()
    assert regained.returncode == 0, regained.stdout + regained.stderr
    s.run()
    assert point() == {"copia": h2.path.name, "hora": "2026-11-28T00:40:00+00:00"}
    # From now on the server cannot publish a new discos.json: its counter goes on privately
    # and the published one falls behind.
    write_json = durable.write_json

    def no_discos(path: Path, value: object, ops: durable.FileOps = durable.REAL) -> None:
        if path.name == "discos.json":
            raise durable.PersistenceError("discos.json: cannot be published")
        write_json(path, value, ops)

    discos = s.base / "publico" / "discos.json"
    behind = json.loads(discos.read_text("utf-8"))[marker]["observacion"]
    with monkeypatch.context() as patched:
        patched.setattr(durable, "write_json", no_discos)
        ahead = visit()
        assert ahead.returncode == 0, ahead.stdout + ahead.stderr
        sent_ahead = observation.read_bytes()
        with pytest.raises(durable.PersistenceError):
            s.run()  # accepted privately, not published
        accepted = s.state()["discos"][marker]["observacion"]
        assert accepted > behind == json.loads(discos.read_text("utf-8"))[marker]["observacion"]
        # The disk loses its state, and its copy, gone from the server too. Its file on the
        # server first is gone (the first case), then comes back as empty bytes (the second).
        shutil.rmtree(disk / "copias" / h2.path.name)
        shutil.rmtree(h2.path)
        observation.unlink()
        (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
        for stop in range(2):
            stopped = visit()
            assert stopped.returncode == 1, stopped.stdout + stopped.stderr
            assert "no se sabe con seguridad" in stopped.stdout, stopped.stdout
            assert (s.receipts / f"resincronizar_{marker}.json").exists()
            assert not observation.exists() or observation.read_bytes() == b""  # nothing sent
            with pytest.raises(durable.PersistenceError):
                s.run()  # no answer can be published
            if stop == 0:
                observation.write_bytes(b"")
        assert point() == {"copia": h2.path.name, "hora": "2026-11-28T00:40:00+00:00"}
    # discos.json can be published again: the answer to the request comes with the counter,
    # and the next visit sends a number above the one accepted. The point goes; the old
    # observation sent again is refused.
    s.run()
    resumed = visit()
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert json.loads(observation.read_text("utf-8"))["secuencia"] > accepted
    s.run()
    assert point() is None
    closed = json.loads((s.receipts / f"resincronizar_{marker}.json").read_text("utf-8"))
    assert closed["nonce"] is None  # the answered request is closed
    observation.write_bytes(sent_ahead)
    assert any("not newer" in r for r in s.run().rejected)
    assert point() is None

    # Residual of E4C3-16 (sixth review): an answered request that was never closed.
    request = s.receipts / f"resincronizar_{marker}.json"

    def published() -> dict[str, object]:
        return dict(json.loads(discos.read_text("utf-8"))[marker])

    # 1. The disk loses its state and its observation cannot be downloaded: it asks with N,
    # and the server answers N with its counter.
    (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
    asked = visit(fail_get="recibo_punto_")
    assert asked.returncode == 1 and "no se sabe con seguridad" in asked.stdout, asked.stdout
    nonce = json.loads(request.read_text("utf-8"))["nonce"]
    assert nonce
    s.run()
    counter = s.state()["discos"][marker]["observacion"]
    assert published()["resincronizacion"] == nonce and published()["observacion"] == counter
    # 2. A new hot copy. The disk loses its state again, and only its request cannot be
    # downloaded: its observation, read back whole, is enough, and the request is closed
    # before the observation goes up. The server accepts it privately; discos.json still
    # shows N with the old counter.
    h3 = publish(
        s.copies,
        "caliente-20261129T004000Z",
        b"hot copy 3",
        dias_excluidos=[{"dia": "2026-11-22", "copia_de_dia": identity, "generacion": GENERATION}],
    )
    (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
    with monkeypatch.context() as patched:
        patched.setattr(durable, "write_json", no_discos)
        sent = visit(fail_get="resincronizar_")
        assert sent.returncode == 0, sent.stdout + sent.stderr
        assert json.loads(request.read_text("utf-8"))["nonce"] is None  # closed
        sent_bytes = observation.read_bytes()
        with pytest.raises(durable.PersistenceError):
            s.run()
        assert published()["resincronizacion"] == nonce  # the public answer is behind
        assert point() == {"copia": h3.path.name, "hora": "2026-11-29T00:40:00+00:00"}
        accepted = s.state()["discos"][marker]["observacion"]
        # 3. The disk loses its state, its observation and its hot copy, gone from the
        # server too. N, closed, is not used again: a new request, and no observation.
        (disk / ".kbot-estado.json").write_text("", encoding="utf-8")
        observation.unlink()
        shutil.rmtree(disk / "copias" / h3.path.name)
        shutil.rmtree(h3.path)
        blocked = visit()
        assert blocked.returncode == 1, blocked.stdout + blocked.stderr
        renewed = json.loads(request.read_text("utf-8"))["nonce"]
        assert renewed and renewed != nonce and not observation.exists()
        with pytest.raises(durable.PersistenceError):
            s.run()
        assert point() == {"copia": h3.path.name, "hora": "2026-11-29T00:40:00+00:00"}
    # The new request is answered; the next observation is above the accepted one, and the
    # point goes. The observation sent in step 2, sent again, is refused.
    s.run()
    final = visit()
    assert final.returncode == 0, final.stdout + final.stderr
    assert json.loads(observation.read_text("utf-8"))["secuencia"] > accepted
    s.run()
    assert point() is None
    observation.write_bytes(sent_bytes)
    assert any("not newer" in r for r in s.run().rejected)
    assert point() is None


def test_a_full_check_that_cannot_save_its_cache_is_done_again(tmp_path: Path) -> None:
    """E4C3-32: a hot copy changes on the disk keeping its size and time, and is gone from the
    server. The full check sees it and sends no point, but cannot save its cache. The next
    ordinary visit checks everything again, so it never trusts the older fingerprint; and
    after a full check the cache keeps only what that check computed."""
    shell = powershell()
    s = Setup(tmp_path / "servidor")
    hot = publish(s.copies, "caliente-20261127T004000Z", b"recoverable hot copy")
    disk = tmp_path / "disco"
    sftp = fake_sftp(tmp_path)
    environment = dict(
        os.environ,
        FAKE_SFTP_COPIAS=str(s.copies),
        FAKE_SFTP_ARCHIVO=str(s.root),
        FAKE_SFTP_DESAFIOS=str(s.base / "publico"),
        FAKE_SFTP_RECIBOS=str(s.receipts),
    )

    def visit(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(SCRIPT),
                "-Destino",
                str(disk),
                "-Sftp",
                str(sftp),
                *extra,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300,
            env=environment,
        )

    s.run()
    first = visit("-Inicializar")
    assert first.returncode == 0, first.stdout + first.stderr
    s.run()
    second = visit()
    assert second.returncode == 0, second.stdout + second.stderr
    s.run()
    marker = disk.joinpath(".kbot-disco").read_text(encoding="utf-8").strip()
    observation = s.receipts / f"recibo_punto_{marker}.json"

    def point() -> object:
        return s.state()["discos"][marker]["punto"]

    assert point() is not None
    dump = disk / "copias" / hot.path.name / "volcado.age"
    data, before = dump.read_bytes(), dump.stat()
    dump.write_bytes(bytes([data[0] ^ 0xFF]) + data[1:])
    os.utime(dump, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (dump.stat().st_size, dump.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    shutil.rmtree(hot.path)  # gone from the server too; its register stays
    blocker = disk / ".kbot-huellas.json.tmp"
    blocker.mkdir()  # the cache cannot be replaced
    full = visit("-Completa")
    assert full.returncode != 0, full.stdout + full.stderr
    assert json.loads(observation.read_bytes())["copia"] is None
    state = json.loads((disk / ".kbot-estado.json").read_text(encoding="utf-8"))
    assert state["completa_pendiente"] is True
    blocker.rmdir()
    s.run()
    assert point() is None
    # A fingerprint of a file that the full check will not look at: it does not survive it.
    cache_path = disk / ".kbot-huellas.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["copias/caliente-20261101T004000Z/volcado.age"] = {"sello": "1:1", "sha256": "0" * 64}
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    ordinary = visit()
    assert ordinary.returncode == 0, ordinary.stdout + ordinary.stderr
    assert "guardar sus huellas" in ordinary.stdout, ordinary.stdout
    assert json.loads(observation.read_bytes())["copia"] is None
    s.run()
    assert point() is None
    state = json.loads((disk / ".kbot-estado.json").read_text(encoding="utf-8"))
    assert state["completa_pendiente"] is False
    cache = json.loads((disk / ".kbot-huellas.json").read_text(encoding="utf-8"))
    key = f"copias/{hot.path.name}/volcado.age"
    assert cache[key]["sha256"] == durable_sha(dump)  # the fingerprint of the bytes as they are
    assert "copias/caliente-20261101T004000Z/volcado.age" not in cache

    later = visit()
    assert later.returncode == 0, later.stdout + later.stderr
    s.run()
    assert point() is None


def durable_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
