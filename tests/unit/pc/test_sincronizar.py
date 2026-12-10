"""tools/pc/sincronizar.ps1 against the real verifier, through a fake sftp (fake_sftp.py),
without a server and without root: with Windows PowerShell 5.1 on the owner's PC, the one the
owner runs, and with pwsh elsewhere, as in the CI. The real sshd and the chroot are tried by
tests/db/test_externo_e2e.py (02 §13.1, point 4, E4c-3, point 7)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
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


def test_the_script_is_saved_as_utf8_with_a_bom() -> None:
    """E4C3-34: Windows PowerShell 5.1 reads a script without a BOM in the code page of
    Windows, and every accent of its messages came out wrong ("sincronizaciÃ³n")."""
    data = SCRIPT.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf"), "UTF-8 with a BOM"
    assert data.count(b"\xef\xbb\xbf") == 1
    data[3:].decode("utf-8")  # and the rest, UTF-8


def test_its_messages_keep_their_accents(tmp_path: Path) -> None:
    """E4C3-34, with the PowerShell that runs it (5.1 on the PC, 7 in the CI): the message of
    a missing disk, written to a UTF-8 file by PowerShell itself so that no console code
    page is in between, keeps its accents."""
    out = tmp_path / "mensaje.txt"
    command = (
        f"try {{ & '{SCRIPT}' -Destino '{tmp_path / 'no-hay-disco'}' }}"
        " catch { [IO.File]::WriteAllText("
        f"'{out}', $_.Exception.Message, (New-Object System.Text.UTF8Encoding($false))) }}"
    )
    done = subprocess.run(
        [
            powershell(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            command,
        ],
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert out.exists(), done
    assert out.read_text(encoding="utf-8").endswith("¿Está conectado el disco externo?")


def decoy_sftp(folder: Path, marker: Path) -> Path:
    """An sftp that must never be used: it leaves a mark and fails."""
    folder.mkdir()
    if sys.platform == "win32":
        decoy = folder / "sftp.cmd"
        decoy.write_text(f'@echo usado> "{marker}"\r\n@exit /b 1\r\n', encoding="utf-8")
    else:
        decoy = folder / "sftp"
        decoy.write_text(f'#!/bin/sh\necho usado > "{marker}"\nexit 1\n', encoding="utf-8")
        decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR)
    return decoy


def first_visit(
    tmp_path: Path,
    s: Setup,
    *extra: str,
    path_first: Path | None = None,
    initialize: bool = True,
    fail_get: str = "",
) -> subprocess.CompletedProcess[str]:
    """A visit to the disk of ``tmp_path``: the first one, with -Inicializar, unless
    ``initialize`` is false."""
    environment = dict(
        os.environ,
        FAKE_SFTP_COPIAS=str(s.copies),
        FAKE_SFTP_ARCHIVO=str(s.root),
        FAKE_SFTP_DESAFIOS=str(s.base / "publico"),
        FAKE_SFTP_RECIBOS=str(s.receipts),
        FAKE_SFTP_CUT_AT_RM="0",
        FAKE_SFTP_CUT_AT_PUT="0",
        FAKE_SFTP_FAIL_GET=fail_get,
    )
    if path_first is not None:
        environment["PATH"] = str(path_first) + os.pathsep + environment["PATH"]
    return subprocess.run(
        [
            powershell(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(SCRIPT),
            "-Destino",
            str(tmp_path / "disco"),
            *(["-Inicializar"] if initialize else []),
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


def test_without_sftp_the_openssh_of_windows_goes_before_the_path(tmp_path: Path) -> None:
    """E4C3-35: with Git's sftp first in the PATH, the script takes OpenSSH of Windows
    (-SftpWindows, by default the sftp.exe of System32/OpenSSH under %SystemRoot%), the one
    that talks to the agent of Windows."""
    s = Setup(tmp_path / "servidor")
    s.run()
    marker = tmp_path / "usado.txt"
    decoy_sftp(tmp_path / "git", marker)
    preferred = fake_sftp(tmp_path)
    done = first_visit(tmp_path, s, "-SftpWindows", str(preferred), path_first=tmp_path / "git")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not marker.exists(), "the sftp of the PATH was used"


def test_an_sftp_given_is_used_even_with_openssh_of_windows(tmp_path: Path) -> None:
    s = Setup(tmp_path / "servidor")
    s.run()
    marker = tmp_path / "usado.txt"
    decoy = decoy_sftp(tmp_path / "openssh", marker)
    done = first_visit(tmp_path, s, "-Sftp", str(fake_sftp(tmp_path)), "-SftpWindows", str(decoy))
    assert done.returncode == 0, done.stdout + done.stderr
    assert not marker.exists(), "-Sftp was not respected"


def test_without_openssh_of_windows_the_path_decides(tmp_path: Path) -> None:
    s = Setup(tmp_path / "servidor")
    s.run()
    folder = tmp_path / "en-el-path"
    folder.mkdir()
    fake_sftp(folder)
    missing = tmp_path / "no-existe" / "sftp.exe"
    done = first_visit(tmp_path, s, "-SftpWindows", str(missing), path_first=folder)
    assert done.returncode == 0, done.stdout + done.stderr


def archive_of(tmp_path: Path, name: str, days: list[date]) -> Setup:
    """A server whose archive has one generation for each of ``days``, and nothing else."""
    s = Setup(tmp_path / name)
    s.conn.generations.clear()
    for number, day in enumerate(days, start=1):
        s.add_generation(str(uuid.UUID(int=number)), day)
    s.run()
    return s


def warnings_of(tmp_path: Path, name: str, days: list[date]) -> list[str]:
    s = archive_of(tmp_path, name, days)
    done = first_visit(tmp_path / name, s, "-Sftp", str(fake_sftp(tmp_path)))
    assert done.returncode == 0, done.stdout + done.stderr
    return [line for line in done.stdout.splitlines() if line.startswith("AVISO:")]


def today() -> date:
    return datetime.now(UTC).date()


def span(first: int, last: int) -> list[date]:
    """The days from ``first`` to ``last`` days ago, both included."""
    return [today() - timedelta(days=ago) for ago in range(first, last - 1, -1)]


def test_a_day_missing_in_the_middle_is_warned_until_it_is_archived(tmp_path: Path) -> None:
    """DC-03: the 20th fails while the 21st to the 29th are archived. The newest day is
    recent, so only the completeness sees it; once the day is archived, the warning goes."""
    gap = today() - timedelta(days=8)
    days = [day for day in span(10, 4) if day != gap]
    s = archive_of(tmp_path, "hueco", days)
    sftp = str(fake_sftp(tmp_path))
    first = first_visit(tmp_path / "hueco", s, "-Sftp", sftp)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "le faltan 1 d" in first.stdout and gap.isoformat() in first.stdout, first.stdout
    assert "no avanza" not in first.stdout
    s.add_generation(str(uuid.UUID(int=99)), gap)
    s.run()
    again = first_visit(tmp_path / "hueco", s, "-Sftp", sftp, initialize=False)
    assert again.returncode == 0, again.stdout + again.stderr
    assert "le faltan" not in again.stdout and "no avanza" not in again.stdout, again.stdout


@pytest.mark.parametrize(
    ("newest", "stale", "missing"),
    [
        (5, False, 0),  # every day up to today minus 5: nothing to say
        (4, False, 0),  # today minus 4 is not due yet, but it is already there
        (6, False, 1),  # 6 days old is still fresh, but today minus 5 is missing
        (7, True, 2),  # more than 6 days old: stale, and two days are missing
    ],
    ids=["up to today-5", "up to today-4", "6 days old", "7 days old"],
)
def test_the_borders_of_freshness_and_completeness(
    tmp_path: Path, newest: int, stale: bool, missing: int
) -> None:
    warnings = warnings_of(tmp_path, "bordes", span(9, newest))
    assert any("no avanza" in w for w in warnings) == stale, warnings
    gaps = [w for w in warnings if "le faltan" in w]
    if missing:
        assert len(gaps) == 1 and f"le faltan {missing} d" in gaps[0], warnings
    else:
        assert gaps == [], warnings


def test_an_empty_catalog_is_not_taken_as_good(tmp_path: Path) -> None:
    warnings = warnings_of(tmp_path, "vacio", [])
    assert any("no tiene ning" in w for w in warnings), warnings


def test_no_variable_of_the_script_takes_the_name_of_a_parameter() -> None:
    """Variables of PowerShell ignore case. A loop variable ``$clave`` once took the place of
    the parameter ``$Clave``, and every sftp of the visit got a date as its key: the fake sftp
    ignores the key, and only the real one of the CI saw it. No assignment in the body of the
    script may use the name of a parameter, but for the two that the script fills itself."""
    text = SCRIPT.read_text(encoding="utf-8-sig")
    block = re.search(r"\nparam\((.*?)\n\)\n", text, flags=re.DOTALL)
    assert block is not None
    parameters = {name.lower() for name in re.findall(r"\$(\w+)", block.group(1))}
    assert {"clave", "destino", "sftp", "sftpwindows"} <= parameters
    body = text[block.end() :]
    assigned = re.findall(
        r"\$(\w+)\s*=(?!=)|foreach\s*\(\s*\$(\w+)\s+in\b|for\s*\(\s*\$(\w+)\s*=",
        body,
        flags=re.IGNORECASE,
    )
    names = {name.lower() for group in assigned for name in group if name}
    filled_by_the_script = {"sftp", "sftpwindows"}  # E4C3-35
    assert (names & parameters) - filled_by_the_script == set()


def result(folder: Path, name: str, kind: str, state: str, ended: datetime) -> None:
    """A result of a restore as the server offers it in restauracion/resultados/."""
    folder.mkdir(parents=True, exist_ok=True)
    document = {
        "formato": "kbot-restauracion-1",
        "id": name,
        "tipo": kind,
        "estado": state,
        "tiempos": {"confirmado": ended.isoformat()},
    }
    (folder / f"{name}.json").write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    ("integral_days_ago", "warned"),
    [(None, "no hay ninguna"), (10, None), (31, "hace 31 d")],
    ids=["none", "10 days", "31 days"],
)
def test_the_integral_restore_is_reminded_after_30_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    integral_days_ago: int | None,
    warned: str | None,
) -> None:
    """«E4c-4b», point 8 (E4C4-22): the newest integral that ended completa counts, by its
    end; a later rehearsal and a later failed integral do not hide it."""
    s = archive_of(tmp_path, "integral", span(9, 5))
    folder = tmp_path / "restauracion" / "resultados"
    now = datetime.now(UTC)
    if integral_days_ago is not None:
        result(
            folder, "a", "integral", "completa", now - timedelta(days=integral_days_ago, hours=1)
        )
    result(folder, "b", "ensayo", "parcial", now - timedelta(days=1))
    result(folder, "c", "integral", "fallida", now - timedelta(hours=2))
    monkeypatch.setenv("FAKE_SFTP_RESTAURACION", str(tmp_path / "restauracion"))
    done = first_visit(tmp_path / "integral", s, "-Sftp", str(fake_sftp(tmp_path)))
    assert done.returncode == 0, done.stdout + done.stderr
    # Only what has no accent: PowerShell 5.1 writes to the console in its code page.
    reminders = [
        line
        for line in done.stdout.splitlines()
        if line.startswith("AVISO:") and "integral con la SD" in line
    ]
    if warned is None:
        assert reminders == [], done.stdout
        assert re.search(r"integral completa: \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC", done.stdout)
    else:
        assert len(reminders) == 1 and warned in reminders[0], done.stdout


RETIRED = {"retirados_sin_copia_vigente": [{"dia": "2026-09-01", "generacion": "G9"}]}


@pytest.mark.parametrize(
    "avisos",
    [
        "as published",
        "retired",
        "absent",
        "download fails",
        b"{cut",
        b"{}",
        b'{"retirados_sin_copia_vigente": "G9"}',
        b'{"retirados_sin_copia_vigente": [{"dia": "2026-09-01"}]}',
        b'{"retirados_sin_copia_vigente": null}',
    ],
    ids=[
        "none",
        "one retired",
        "absent",
        "download fails",
        "unreadable",
        "empty object",
        "not a list",
        "an entry without its generation",
        "null",
    ],
)
def test_a_retired_day_without_a_current_copy_is_warned(
    tmp_path: Path, avisos: bytes | str
) -> None:
    """E4C4-34: what the server says in avisos.json goes to the owner, one warning for each
    retired day without a current external copy, with its day and its generation; an empty
    list warns of nothing. A file that is missing, cannot be downloaded or read, or has not
    that shape warns that it is not known. The server of the fixture publishes it, as since
    E4c-4b in every run; each case starts from what it published, or from a retired day."""
    s = archive_of(tmp_path, "avisos", span(9, 5))
    public = s.base / "publico" / "avisos.json"
    assert json.loads(public.read_text(encoding="utf-8")) == {"retirados_sin_copia_vigente": []}
    public.write_text(json.dumps(RETIRED), encoding="utf-8")
    if avisos == "as published":
        public.write_text(json.dumps({"retirados_sin_copia_vigente": []}), encoding="utf-8")
    elif avisos == "absent":
        public.unlink()
    elif isinstance(avisos, bytes):
        public.write_bytes(avisos)
    fail = "avisos.json" if avisos == "download fails" else ""
    done = first_visit(tmp_path / "avisos", s, "-Sftp", str(fake_sftp(tmp_path)), fail_get=fail)
    assert done.returncode == 0, done.stdout + done.stderr
    # Only what has no accent: PowerShell 5.1 writes to the console in its code page.
    warnings = [
        line
        for line in done.stdout.splitlines()
        if line.startswith("AVISO:") and ("avisos.json" in line or "sin copia externa" in line)
    ]
    if avisos == "retired":
        assert len(warnings) == 1 and "G9" in warnings[0] and "(2026-09-01)" in warnings[0]
    elif avisos == "as published":
        assert warnings == [], done.stdout
    else:
        assert len(warnings) == 1 and "avisos.json" in warnings[0], done.stdout
        assert "G9" not in warnings[0]
