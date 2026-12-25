"""The local register of the watchdog (``02`` §7.7.8; rule PR8): a chain that says when one of its
lines was changed, and that a crash never breaks."""

from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from kbot.upload.durable import FileOps
from kbot.watchdog import registro as modulo
from kbot.watchdog.registro import Registro, RegistroError, leer

T0 = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


def reloj() -> Callable[[], datetime]:
    seconds = iter(range(10**6))
    return lambda: T0 + timedelta(seconds=next(seconds))


@contextmanager
def carpeta() -> Iterator[Path]:
    """A new folder for each example of Hypothesis."""
    path = Path(tempfile.mkdtemp())
    try:
        yield path
    finally:
        shutil.rmtree(path)


HECHOS = st.lists(
    st.tuples(
        st.sampled_from(("infraccion", "caida", "vuelta", "alerta")),
        st.dictionaries(st.text(max_size=5), st.text(max_size=8) | st.integers(0, 99), max_size=3),
    ),
    min_size=1,
    max_size=6,
)


def dicho(reg: Registro) -> list[tuple[str, Any]]:
    return [(x.clase, dict(x.datos)) for x in reg.lineas()]


@settings(deadline=None)
@given(HECHOS, st.data())
def test_what_was_written_is_read_back_by_whoever_opens_it(
    hechos: list[tuple[str, Any]], data: st.DataObject
) -> None:
    """Two processes write in turns, and each one sees what the other left."""
    with carpeta() as path:
        dos = [Registro(path, reloj()), Registro(path, reloj())]
        for clase, datos in hechos:
            dos[data.draw(st.integers(0, 1))].anotar(clase, datos)
        check("PR8", dicho(Registro(path, reloj())) == hechos, "it does not say what was written")
        check("PR8", leer(path)[1] == [], "a break that nobody made")


@settings(deadline=None)
@given(HECHOS, st.data())
def test_a_crash_at_any_byte_of_the_last_line_loses_only_that_line(
    hechos: list[tuple[str, Any]], data: st.DataObject
) -> None:
    with carpeta() as path:
        reg = Registro(path, reloj())
        for clase, datos in hechos:
            reg.anotar(clase, datos)
        archivo = path / "registro-1.jsonl"
        whole = archivo.read_bytes()
        last = whole.rfind(b"\n", 0, -1) + 1
        cut = data.draw(st.integers(last, len(whole) - 1))
        archivo.write_bytes(whole[:cut])
        cortada = cut > last
        check("PR8", leer(path)[1] == [], "a crash is taken for a break")
        reg = Registro(path, reloj())
        corte = [x for x in reg.lineas() if x.clase == "corte"]
        check("PR8", len(corte) == cortada, f"{len(corte)} cuts, and there was {int(cortada)}")
        check("PR8", dicho(reg)[: len(hechos) - 1] == hechos[:-1], "a line of before is lost")
        apartes = [p.read_bytes() for p in path.glob("*.cortada-*")]
        check("PR8", apartes == [whole[last:cut]] * cortada, "what was cut is not kept")
        reg.anotar("vuelta", {})
        check("PR8", leer(path)[1] == [], "the chain does not go on after the crash")
        check("PR8", len(list(path.glob("registro-*.jsonl"))) == 1, "a new file after a crash")


@settings(deadline=None)
@given(HECHOS.filter(lambda x: len(x) >= 2), st.data())
def test_a_line_changed_taken_away_or_moved_is_seen(
    hechos: list[tuple[str, Any]], data: st.DataObject
) -> None:
    """The last one taken away whole is not: only the base has the other half of an action."""
    with carpeta() as path:
        reg = Registro(path, reloj())
        for clase, datos in hechos:
            reg.anotar(clase, datos)
        archivo = path / "registro-1.jsonl"
        lines = archivo.read_bytes().splitlines(keepends=True)
        k = data.draw(st.integers(0, len(lines) - 2))
        what = data.draw(st.sampled_from(("a byte", "taken away", "moved", "twice", "rewritten")))
        if what == "a byte":
            i = data.draw(st.integers(0, len(lines[k]) - 1))
            other = data.draw(st.integers(0, 255).filter(lambda b: b != lines[k][i]))
            lines[k] = lines[k][:i] + bytes([other]) + lines[k][i + 1 :]
        elif what == "taken away":
            del lines[k]
        elif what == "moved":
            lines[k], lines[k + 1] = lines[k + 1], lines[k]
        elif what == "twice":
            lines.insert(k, lines[k])
        else:  # with a fingerprint of its own, as who knows the format would
            before = modulo.PRIMERA if k == 0 else reg.cadenas[0].lineas[k - 1].huella
            lines[k] = modulo._linea(k + 1, "x", "alerta", {}, before) + b"\n"
        archivo.write_bytes(b"".join(lines))
        changed = archivo.read_bytes()
        check("PR8", bool(leer(path)[1]), f"{what}, the line {k + 1}: nobody sees it")
        reg = Registro(path, reloj())
        check("PR8", bool(reg.roturas), f"{what}: who opens it does not know")
        check("PR8", dicho(reg)[:k] == hechos[:k], "what holds before the break is lost")
        reg.anotar("vuelta", {})
        check("PR8", archivo.read_bytes() == changed, "the broken file was written on")
        otra = Registro(path, reloj())
        check("PR8", otra.roturas == [], f"a break told twice: {otra.roturas}")
        check("PR8", len(leer(path)[1]) == 1, "the break is no longer there, or there are two")
        segundo = [(x.numero, x.clase) for x in otra.cadenas[1].lineas]
        check("PR8", segundo == [(1, "rotura"), (2, "vuelta")], f"the new file says {segundo}")


@pytest.mark.parametrize("what", ("spaces", "a field more", "a field less", "not an object"))
def test_a_line_has_one_form_only(tmp_path: Path, what: str) -> None:
    """With its own fingerprint right, and following the chain."""
    Registro(tmp_path, reloj()).anotar("alerta", {"n": 1})
    archivo = tmp_path / "registro-1.jsonl"
    said = json.loads(archivo.read_bytes())
    del said["huella"]
    if what == "a field more":
        said["otro"] = 1
    elif what == "a field less":
        del said["at"]
    said["huella"] = modulo._sha(modulo.canonicalize(said))
    raw = modulo.canonicalize(said)
    if what == "spaces":
        raw = raw.replace(b",", b", ")
    archivo.write_bytes((b"[1]" if what == "not an object" else raw) + b"\n")
    check("PR8", bool(leer(tmp_path)[1]), f"{what}: it is taken for a line of its own")


def test_one_process_goes_on_in_the_file_that_the_other_began(tmp_path: Path) -> None:
    """What it had read holds no more: the other found the break first."""
    uno = Registro(tmp_path, reloj())
    uno.anotar("alerta", {"n": 1})
    archivo = tmp_path / "registro-1.jsonl"
    archivo.write_bytes(roto := archivo.read_bytes().replace(b'"n":1', b'"n":2'))
    Registro(tmp_path, reloj()).anotar("alerta", {"n": 3})
    uno.anotar("alerta", {"n": 4})
    check("PR8", archivo.read_bytes() == roto, "it wrote on the broken file")
    found = [x.datos.get("n") for x in Registro(tmp_path, reloj()).cadenas[1].lineas]
    check("PR8", found == [None, 3, 4], f"the new file says {found}")


def test_a_file_changed_after_its_break_does_not_hide_the_next_one(tmp_path: Path) -> None:
    """The next file named it by its fingerprint: that is seen, and its own lines still count."""
    Registro(tmp_path, reloj()).anotar("alerta", {"n": 1})
    uno = tmp_path / "registro-1.jsonl"
    uno.write_bytes(uno.read_bytes().replace(b'"n":1', b'"n":2'))
    Registro(tmp_path, reloj()).anotar("actuacion", {"actuacion": "a"})
    uno.write_bytes(uno.read_bytes() + b"{}\n")
    reg = Registro(tmp_path, reloj())
    motivos = [(r.archivo, r.motivo) for r in reg.roturas]
    check("PR8", ("registro-2.jsonl", "no nombra al archivo anterior") in motivos, str(motivos))
    check("PR8", [x.datos["actuacion"] for x in reg.pendientes()] == ["a"], "the action is lost")
    uno.unlink()
    motivos = [(r.archivo, r.motivo) for r in leer(tmp_path)[1]]
    check(
        "PR8", ("registro-1.jsonl", "falta el archivo") in motivos, f"a file taken away: {motivos}"
    )


class Fallo(FileOps):
    """The disk fails at the n-th step."""

    def __init__(self, n: int) -> None:
        self.left = n

    def _paso(self) -> None:
        self.left -= 1
        if self.left == 0:
            raise OSError(errno.ENOSPC, "disk full")

    def write(self, path: Path, data: bytes) -> None:
        self._paso()
        super().write(path, data)

    def fsync_file(self, path: Path) -> None:
        self._paso()
        super().fsync_file(path)

    def rename(self, source: Path, target: Path) -> None:
        self._paso()
        super().rename(source, target)

    def fsync_directory(self, directory: Path) -> None:
        self._paso()
        super().fsync_directory(directory)


@pytest.mark.parametrize("n", range(1, 4))
def test_a_disk_that_fails_leaves_no_line_and_says_so(tmp_path: Path, n: int) -> None:
    reg = Registro(tmp_path, reloj())
    reg.ops = Fallo(n)
    escritas = []
    for k in range(3):
        try:
            reg.anotar("alerta", {"k": k})
            escritas.append(("alerta", {"k": k}))
        except RegistroError:
            pass
    check("PR8", len(escritas) == 2, f"it failed {3 - len(escritas)} times")
    check("PR8", dicho(reg) == escritas, "a line that failed is there, or the other way")
    check("PR8", dicho(Registro(tmp_path, reloj())) == escritas, "the disk says something else")


def test_the_first_line_assures_the_folder_also_after_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = Registro(tmp_path, reloj())
    reg.ops = Fallo(2)  # the second step is the folder
    failed = False
    try:
        reg.anotar("alerta", {})
    except RegistroError:
        failed = True
    check("PR8", failed, "its second step is not the folder")
    carpetas: list[Path] = []
    monkeypatch.setattr(reg.ops, "fsync_directory", carpetas.append)
    reg.anotar("alerta", {})
    reg.anotar("alerta", {})
    check("PR8", carpetas == [tmp_path], f"the folder was assured {len(carpetas)} times")


def test_an_action_is_pending_until_its_result(tmp_path: Path) -> None:
    reg = Registro(tmp_path, reloj())
    for name in "ab":
        reg.anotar("actuacion", {"actuacion": name, "causa": "riesgo_parado"})
    reg.anotar("resultado", {"actuacion": "a", "efecto": "parada"})
    for r in (reg, Registro(tmp_path, reloj())):
        found = [x.datos["actuacion"] for x in r.pendientes()]
        check("PR8", found == ["b"], f"pending: {found}")


def test_a_photo_is_on_the_disk_before_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pasos: list[str] = []

    def anotado(name: str, real: Any) -> Any:
        def paso(self: FileOps, *args: Any) -> Any:
            pasos.append(name)
            return real(self, *args)

        return paso

    for name in ("write", "fsync_file", "rename", "fsync_directory"):
        monkeypatch.setattr(FileOps, name, anotado(name, getattr(FileOps, name)))
    reg = Registro(tmp_path, reloj())
    reg.guardar_foto(b"una")
    pasos.clear()
    reg.guardar_foto(b"otra")
    check("PR8", pasos == ["write", "fsync_file", "rename", "fsync_directory"], str(pasos))


@pytest.mark.parametrize("n", range(1, 5))
def test_a_photo_is_whole_or_it_is_not_there(tmp_path: Path, n: int) -> None:
    foto = b'{"at":"2026-12-25T08:00:00.000000Z"}' * 50
    reg = Registro(tmp_path, reloj())
    reg.ops = Fallo(n)
    with pytest.raises(RegistroError):
        reg.guardar_foto(foto)
    reg = Registro(tmp_path, reloj())
    huella = reg.guardar_foto(foto)
    assert reg.guardar_foto(foto) == huella
    check("PR8", reg.foto(huella) == foto, "the photo is another one")
    archivo = tmp_path / "fotos" / f"{huella}.json.gz"
    archivo.write_bytes(modulo.gzip.compress(foto + b" ", mtime=0))
    with pytest.raises(RegistroError, match="is not the one of its name"):
        reg.foto(huella)


def test_the_register_waits_for_the_other_and_then_says_it_is_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = Registro(tmp_path, reloj())
    monkeypatch.setattr(modulo, "ESPERA", 0.1)
    fd = modulo.acquire_machine_lock(tmp_path / "registro.lock")
    antes = time.monotonic()
    try:
        with pytest.raises(RegistroError, match="taken"):
            reg.anotar("alerta", {})
    finally:
        check("PR8", time.monotonic() - antes < 5, "it waited for longer than it says")
        modulo.release_machine_lock(fd)
    reg.anotar("alerta", {})
    assert os.listdir(tmp_path).count("registro-1.jsonl") == 1


# --- the round (F5E6-05) ---


def abre(reg: Registro) -> bool:
    try:
        reg.abrir_ronda()
    except RegistroError as error:
        return "no action says so" not in str(error)
    return True


def quitar(path: Path, cuantas: int) -> None:
    """Take whole lines from the end of the chain."""
    archivo = path / "registro-1.jsonl"
    lines = archivo.read_bytes().splitlines(keepends=True)
    archivo.write_bytes(b"".join(lines[: len(lines) - cuantas]))


@settings(deadline=None)
@given(st.lists(st.sampled_from(("abre", "cierra", "anota", "muere")), max_size=10))
def test_a_process_knows_whether_the_one_before_left_its_round_open(pasos: list[str]) -> None:
    with carpeta() as path:
        reg, abierta, n = Registro(path, reloj()), False, 0
        for paso in pasos:
            if paso == "abre" and not abierta:
                check("PR11", reg.abrir_ronda() == n + 1, "the rounds do not follow")
                abierta, n = True, n + 1
            elif paso == "cierra" and abierta:
                reg.cerrar_ronda()
                abierta = False
            elif paso == "anota":
                reg.anotar("alerta", {})
            elif paso == "muere":
                reg = Registro(path, reloj())
                perdido = reg.sin_evidencia()
                check("PR11", len(perdido) == abierta, f"open: {abierta}, and it says {perdido}")
                if abierta:
                    check("PR11", not abre(reg), "it opens another before its action")
                    otra = Registro(path, reloj())
                    check("PR11", otra.sin_evidencia() == perdido, "another name for the same")
                    reg.anotar("actuacion", {"actuacion": f"a{n}", "origen": perdido[0]})
                    reg.abrir_ronda()
                    reg.cerrar_ronda()
                    abierta, n = False, n + 1
        check("PR8", leer(path)[1] == [], "a break that nobody made")


@settings(deadline=None)
@given(st.integers(0, modulo.BLOQUE - 1), st.integers(0, 255), st.booleans())
def test_a_block_written_by_halves_is_an_open_round(i: int, byte: int, corto: bool) -> None:
    with carpeta() as path:
        reg = Registro(path, reloj())
        reg.abrir_ronda()
        reg.cerrar_ronda()
        ronda = path / "ronda"
        whole = ronda.read_bytes()
        assert len(whole) == modulo.BLOQUE
        ronda.write_bytes(whole[:i] if corto else whole[:i] + bytes([byte]) + whole[i + 1 :])
        roto = ronda.read_bytes() != whole
        found = Registro(path, reloj()).sin_evidencia()
        check("PR11", len(found) == roto, f"broken: {roto}, and it says {found}")


def test_whole_lines_taken_from_the_end_are_missed_up_to_the_last_round(tmp_path: Path) -> None:
    reg = Registro(tmp_path, reloj())
    reg.anotar("alerta", {"k": 1})
    reg.abrir_ronda()
    reg.anotar("infraccion", {"k": 2})
    reg.cerrar_ronda()
    reg.anotar("alerta", {"k": 3})
    quitar(tmp_path, 1)  # written after the last round: nothing says that it was there
    check("PR8", Registro(tmp_path, reloj()).roturas == [], "it says more than it knows")
    quitar(tmp_path, 1)
    check("PR8", leer(tmp_path)[1] == [], "the chain alone cannot see it")
    reg = Registro(tmp_path, reloj())
    motivos = [r.motivo for r in reg.roturas]
    check("PR8", motivos == ["falta la línea que nombra la última ronda"], str(motivos))
    found = reg.sin_evidencia()
    check("PR11", len(found) == 1, f"it is not something lost: {found}")
    perdido = found[0]
    reg = Registro(tmp_path, reloj())
    check("PR11", reg.sin_evidencia() == (perdido,), "it is forgotten before its action")
    reg.anotar("actuacion", {"actuacion": "a", "origen": perdido})
    reg.abrir_ronda()
    check("PR11", Registro(tmp_path, reloj()).roturas == [], "a break told twice")


def test_a_round_that_is_not_there_was_taken_away(tmp_path: Path) -> None:
    reg = Registro(tmp_path, reloj())
    check("PR11", reg.sin_evidencia() == (), "a new register has lost nothing")
    reg.anotar("alerta", {})
    (tmp_path / "ronda").unlink()
    reg = Registro(tmp_path, reloj())
    found = reg.sin_evidencia()
    check("PR11", len(found) == 1, f"it is not something lost: {found}")
    perdido = found[0]
    reg.anotar("actuacion", {"actuacion": "a", "origen": perdido})
    reg.abrir_ronda()
    reg.cerrar_ronda()
    check("PR11", Registro(tmp_path, reloj()).sin_evidencia() == (), "it does not end")


def test_a_full_disk_does_not_stop_the_round_and_a_broken_one_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = Registro(tmp_path, reloj())
    antes = (tmp_path / "ronda").stat().st_ino

    def lleno(self: FileOps, *args: Any) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(FileOps, "write", lleno)
    try:
        reg.abrir_ronda()
        reg.cerrar_ronda()
    except RegistroError as error:
        check("PR11", False, f"it needs room: {error}")
    check("PR11", (tmp_path / "ronda").stat().st_ino == antes, "it is another file")
    monkeypatch.setattr(FileOps, "fsync_file", lleno)
    with pytest.raises(RegistroError, match="ronda"):
        reg.abrir_ronda()


def test_an_infraction_is_pending_until_it_ends(tmp_path: Path) -> None:
    reg = Registro(tmp_path, reloj())
    una, dos, tres = (reg.anotar("infraccion", {"parada": x}).huella for x in "abc")
    reg.anotar("actuacion", {"actuacion": "a", "infraccion": una})
    reg.anotar("atendida", {"infraccion": dos})
    for r in (reg, Registro(tmp_path, reloj())):
        found = [x.huella for x in r.infracciones()]
        check("PR11", found == [tres], f"pending: {found}")
