"""The loop of ``svc-watchdog`` (``02`` §7.7.7 and §7.7.8), without the base: random worlds where
the limits are touched, ``svc-risk`` sees them or not, the disk fails, the base goes and comes back
and the process dies at any step. The register is the real one.

The rules, as "PRn | what failed", are those of §7.7.11: PR5 an action has its effect once and goes
before anything else, PR6 no breach is lost and nothing else raises a halt, and PR11 no beat after
something that may have been lost, without its halt."""

from __future__ import annotations

import errno
import hashlib
import json
import random
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.capa.actuaciones import Infraccion
from kbot.core.clock import from_rfc3339, to_rfc3339
from kbot.procesos.__main__ import con_registro
from kbot.procesos.comun import Averias, ConexionPerdida, mantener
from kbot.procesos.watchdog import Bucle
from kbot.upload.durable import FileOps
from kbot.watchdog.__main__ import main
from kbot.watchdog.cuaderno import Cuaderno, OtraCuenta
from kbot.watchdog.registro import Registro, RegistroError, Ronda, foto, leer
from tests.unit.procesos.reloj import T0, RelojFalso, nada
from tests.unit.watchdog.test_registro import ESTROPEADAS, estropea

CALMA = 150.0  # the last seconds of a world, without anything that fails
PARADAS = ("limite_diario", "halt_dd", "parada_general")
CAUSAS = ("desacuerdo", "riesgo_parado", "sin_evidencia")


def check(rule: str, condition: bool, what: str) -> None:
    if not condition:
        raise AssertionError(f"{rule} | {what}")


class Muerte(BaseException):
    """The process ends here."""


@dataclass
class Disco(FileOps):
    """Memory, but for the deaths and for the times when it does not write."""

    mundo: Mundo

    def _paso(self) -> None:
        self.mundo.muere()
        if self.mundo.roto > self.mundo.reloj.t:
            raise OSError(errno.ENOSPC, "no space left")

    def write(self, path: Path, data: bytes) -> None:
        self._paso()
        super().write(path, data)
        self.mundo.muere()

    def fsync_file(self, path: Path) -> None:
        self._paso()

    def rename(self, source: Path, target: Path) -> None:
        self._paso()
        super().rename(source, target)

    def fsync_directory(self, directory: Path) -> None:
        self._paso()


@dataclass
class Sesion:
    cuenta: int
    run_id: str
    inicio: float


@dataclass
class Mundo:
    carpeta: Path
    rng: random.Random
    fin: float = 600.0
    p_muerte: float = 0.0
    p_corte: float = 0.0
    p_disco: float = 0.0
    p_toque: float = 0.0
    reloj: RelojFalso = field(default_factory=RelojFalso)
    roto: float = 0.0  # until when the disk does not write
    caida: float = 0.0  # until when the base is not there
    # svc-risk: up to when it is stopped, its next evaluation, and what its state has
    parado: float = 0.0
    evaluaciones: list[float] = field(default_factory=list)
    estado: set[str] = field(default_factory=set)
    # the base: the state of each action, and when it came
    acciones: dict[str, str] = field(default_factory=dict)
    dicho: dict[str, dict[str, Any]] = field(default_factory=dict)  # their requests
    pedidas: list[tuple[float, dict[str, Any]]] = field(default_factory=list)
    latidos: list[float] = field(default_factory=list)
    # what the watchdog saw, and what nobody will see again
    vistas: list[tuple[float, tuple[str, ...]]] = field(default_factory=list)
    caidas: int = 0
    muertes: int = 0
    fotos: int = 0
    alertadas: list[str] = field(default_factory=list)
    dichas: list[str] = field(default_factory=list)
    # what a task found wrong: the loop would take its error for a failure of the task
    fallos: list[str] = field(default_factory=list)

    def vale(self, rule: str, condition: bool, what: str) -> None:
        if not condition:
            self.fallos.append(f"{rule} | {what}")

    @property
    def calma(self) -> bool:
        return self.reloj.t >= self.fin - CALMA

    def suerte(self, p: float) -> bool:
        return not self.calma and self.rng.random() < p

    def muere(self) -> None:
        if self.suerte(self.p_muerte):
            raise Muerte

    # -- svc-risk ---------------------------------------------------------------------------------

    def pasa(self) -> None:
        """What happened meanwhile: the evaluations of ``svc-risk`` that were due."""
        last = self.evaluaciones[-1] if self.evaluaciones else 0.0
        while (at := last + 15.0) <= self.reloj.t:
            last = at
            if at < self.parado or at < self.caida:
                continue
            for key, state in self.acciones.items():  # the action first
                if state == "aplicada":
                    self.acciones[key] = "integrada"
                    self.estado |= set(self.dicho[key]["paradas"])
            touched = {p for t, ps in self.vistas if t <= at for p in ps}
            self.estado |= {p for p in touched - self.estado if self.rng.random() < 0.3}
            self.evaluaciones.append(at)
        if self.suerte(0.01):
            self.parado = self.reloj.t + self.rng.uniform(0, 120)

    def paradas_en(self, *states: str) -> set[str]:
        """The halts of the actions that are in one of those states."""
        said = [self.dicho[key] for key, state in self.acciones.items() if state in states]
        return {name for request in said for name in request.get("paradas", ())}

    # -- what the oracle says ---------------------------------------------------------------------

    def a_salvo(self, at: float, paradas: Sequence[str]) -> bool:
        """What was seen then is in the state of the F4, in an action, or in a halt for what may
        have been lost."""
        if any(t >= at and p["causa"] == "sin_evidencia" for t, p in self.pedidas):
            return True
        acted = {name for t, p in self.pedidas if t >= at for name in p.get("paradas", ())}
        return set(paradas) <= self.estado | acted

    def ronda(self) -> Ronda | None:
        return Ronda.de((self.carpeta / "ronda").read_bytes())

    # -- the process ------------------------------------------------------------------------------

    @contextmanager
    def sesiones(self) -> Iterator[Any]:
        self.muere()
        if self.reloj.t < self.caida:
            if self.reloj.t % 2 < 1:  # it is there, and does not answer in time
                raise psycopg.errors.TransactionTimeout("terminating connection")
            raise psycopg.OperationalError("the base is not there")
        yield Sesion(1, f"run-{self.reloj.t}", self.reloj.t)

    def corre(self) -> None:
        """One process after another, until the end."""
        self.reloj.fin = self.fin
        while not self.reloj.parado():
            self.bucle = None
            try:
                reg = Registro(self.carpeta, self.reloj.ahora, Disco(self))
                self.bucle = Bucle(Cuaderno(reg, 1), self.reloj, nada)
                mantener(
                    con_registro(self.sesiones, self.bucle),  # type: ignore[arg-type]
                    self._servir,
                    self.reloj,
                    nada,
                )
            except Muerte:
                self.muertes += 1
                self.reloj.t += self.rng.uniform(0, 20)
            except RegistroError:
                self.reloj.t += 10  # systemd starts it again
        self.mira()

    def mira(self) -> None:
        if self.fallos:
            raise AssertionError(self.fallos[0])

    bucle: Bucle | None = None

    def _servir(self, sesion: Any) -> None:
        assert self.bucle is not None
        tasks = Tareas(self, sesion)
        self.bucle.servir(tasks, Averias(self.reloj, tasks.alertar, lambda: tasks.cortada))


def ident(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class Tareas:
    mundo: Mundo
    sesion: Sesion
    cortada: bool = False

    def _llama(self, antes: bool) -> None:
        """Before and after what the base does: it takes its time, and it may go, or the process
        die."""
        m = self.mundo
        m.reloj.t += m.rng.uniform(0, 0.05)
        m.muere()
        if self.cortada or m.suerte(m.p_corte):
            if not self.cortada:
                m.caidas, m.caida = m.caidas + 1, m.reloj.t + m.rng.choice((0.0, 5.0, 40.0, 100.0))
            self.cortada = True
            raise psycopg.OperationalError("the connection is lost")
        if antes:
            m.pasa()

    def alertar(self, clave: str, *_: Any) -> None:
        self._llama(True)
        self.mundo.dichas.append(clave)

    def observar(self) -> Infraccion | None:
        m = self.mundo
        self._llama(True)
        last = m.ronda()
        m.vale("PR11", last is not None and last.abierta, "it looks before it says so on the disk")
        if not m.suerte(m.p_toque):
            self._llama(False)
            return None
        waiting = m.paradas_en("aplicada", "en_conflicto")
        names = [p for p in PARADAS if p not in m.estado | waiting and m.rng.random() < 0.6]
        if not names:
            return None
        m.fotos += 1
        m.vistas.append((m.reloj.t, tuple(names)))
        photo = f"foto-{m.fotos}"
        data = {"cuenta": 1, "foto_sha256": ident(photo), "paradas": names,
                "visto": to_rfc3339(m.reloj.ahora())}  # fmt: skip
        m.muere()
        return Infraccion(data, photo)

    def desenlace(self, infraccion: Infraccion) -> Any:
        m = self.mundo
        self._llama(True)
        seen = (infraccion.visto - T0).total_seconds()
        if set(infraccion.paradas) <= m.estado:
            return "atendida"
        if any(t >= seen for t in m.evaluaciones):
            return "desacuerdo"
        old = seen < self.sesion.inicio or m.reloj.t - seen >= 30
        return "riesgo_parado" if old else None

    def actuar(self, peticion: str, photo: str | None) -> str:
        m, key, said = self.mundo, ident(peticion), json.loads(peticion)
        self._llama(True)
        if m.roto <= m.reloj.t:
            told = {x.datos["actuacion"] for c in leer(m.carpeta)[0] for x in c.lineas
                    if x.clase == "actuacion"}  # fmt: skip
            m.vale("PR5", key in told, "it goes to the base before it is on the disk")
        if key not in m.acciones:
            lost = said["causa"] == "sin_evidencia"
            m.vale("PR5", said["causa"] in CAUSAS, f"an action by {said['causa']}")
            waiting = m.paradas_en("aplicada", "en_conflicto")
            twice = waiting & set(said.get("paradas", ()))
            m.vale("PR5", not twice, f"another action for {twice}")
            m.vale("PR6", lost or ident(photo or "") == said["foto_sha256"], "another snapshot")
            if not lost and m.roto <= m.reloj.t:
                try:
                    foto(m.carpeta, said["foto_sha256"])
                except RegistroError as error:
                    m.vale("PR6", False, f"its snapshot is not on the disk: {error}")
            seen = 0.0 if lost else (from_rfc3339(said["visto"]) - T0).total_seconds()
            same = not any(t >= seen for t in m.evaluaciones)
            seen_too = not lost and set(said["paradas"]) <= m.estado
            m.acciones[key] = ("en_conflicto" if lost else "aplicada" if same
                               else "superada" if seen_too else "en_conflicto")  # fmt: skip
            m.dicho[key] = said
            m.pedidas.append((m.reloj.t, said))
        self._llama(False)
        return m.acciones[key]

    def vigilar(self) -> None:
        self._llama(True)

    def alertas(self) -> Sequence[str]:
        self._llama(True)
        if self.mundo.suerte(0.02):
            self.mundo.alertadas.append(f"a{len(self.mundo.alertadas)}")
            return self.mundo.alertadas[-1:]
        return ()

    def latir(self) -> None:
        m = self.mundo
        for at, names in m.vistas:
            m.vale("PR11", m.a_salvo(at, names), f"a beat at {m.reloj.t:.1f}, and {names} of "
                  f"{at:.1f} is nowhere")  # fmt: skip
        last = m.ronda()
        m.vale("PR11", last is not None and not last.abierta, "it beats with its round open")
        self._llama(True)
        m.latidos.append(m.reloj.t)


def mundo(tmp_path: Path, seed: int, **p: float) -> Mundo:
    found = Mundo(tmp_path, random.Random(seed), **p)
    rng = found.rng
    if found.p_disco:  # each some time without writing
        at = rng.uniform(0, 200)

        def tic(t: float = at, n: float = rng.uniform(5, 90)) -> float:
            if t <= found.reloj.t < min(t + n, found.fin - CALMA):
                found.roto = min(t + n, found.fin - CALMA)
            return found.reloj.t

        found.reloj.tic = tic  # type: ignore[method-assign]
    return found


def acaba(m: Mundo) -> None:
    """In the calm of the end, everything has its end and it beats again."""
    assert m.bucle is not None
    check("PR6", m.bucle.cuaderno.casos == [], f"still open: {m.bucle.cuaderno.casos}")
    for at, names in m.vistas:
        check("PR6", m.a_salvo(at, names), f"{names} of {at:.1f} is nowhere")
    after = [t for t in m.latidos if t > m.fin - 40]
    check("PR11", bool(after), f"it does not beat again: {m.latidos[-3:]}")
    chains, breaks = leer(m.carpeta)
    check("PR8", breaks == [], f"{breaks}")
    lines = [x for c in chains for x in c.lineas]
    acted = {x.datos["actuacion"] for x in lines if x.clase == "actuacion"}
    check("PR5", set(m.acciones) == acted, "the base and the register do not say the same")
    ended = [x.datos["actuacion"] for x in lines if x.clase == "resultado"]
    check("PR5", set(ended) == acted, "an action without its result")
    again = Registro(m.carpeta, m.reloj.ahora)
    left = (again.infracciones(), again.pendientes())
    check("PR6", left == ((), ()), f"the next process would find it open: {left}")
    told = [x.clase for x in lines if x.clase in ("caida", "vuelta")]
    whole = ["caida", "vuelta"] * (len(told) // 2)
    check("PR6", told == whole, f"the outages in the register: {told}")


@pytest.mark.parametrize("seed", range(60))
def test_nothing_that_it_saw_is_lost(tmp_path: Path, seed: int) -> None:
    """With everything that may fail at once."""
    m = mundo(tmp_path, seed, p_muerte=0.002, p_corte=0.01, p_disco=seed % 2, p_toque=0.3)
    m.corre()
    acaba(m)


@pytest.mark.parametrize("seed", range(20))
def test_an_outage_without_a_breach_raises_nothing(tmp_path: Path, seed: int) -> None:
    """Neither the base nor the disk, if the process lives (PR6)."""
    m = mundo(tmp_path, seed, p_corte=0.03, p_disco=seed % 2)
    m.corre()
    acaba(m)
    check("PR6", m.caidas > 0 and m.acciones == {}, f"{m.caidas} outages: {m.acciones}")
    if not seed % 2:
        lines = [x for c in leer(tmp_path)[0] for x in c.lineas]
        told = [x.clase for x in lines if x.clase != "alerta"]
        check("PR6", told == ["caida", "vuelta"] * m.caidas, f"{m.caidas} outages: {told}")
        keys = [x.datos["clave"] for x in lines if x.clase == "alerta"]
        check("PR8", keys == m.alertadas, f"alerts without their line: {keys}")


def test_a_quiet_watchdog_beats_each_round(tmp_path: Path) -> None:
    m = mundo(tmp_path, 1)
    m.corre()
    gaps = [b - a for a, b in zip(m.latidos, m.latidos[1:], strict=False)]
    check("PR11", len(m.latidos) >= 39 and max(gaps) < 15.5, f"{len(m.latidos)}: {max(gaps)}")
    told = {x.clase for c in leer(tmp_path)[0] for x in c.lineas} - {"alerta"}
    check("PR6", told == set(), f"lines without anything to say: {told}")


def test_a_death_with_its_round_closed_is_no_loss(tmp_path: Path) -> None:
    m = mundo(tmp_path, 1, fin=300.0)
    m.fin, end = 100.0, m.fin
    m.corre()
    m.fin, m.reloj.t = end, 120.0
    m.corre()
    check("PR6", m.acciones == {} and m.latidos[-1] > 280, f"{m.acciones}")


def test_a_round_that_nobody_closed_is_a_halt_before_the_first_beat(tmp_path: Path) -> None:
    """The one of before may have seen something: once, and the next process does not repeat it."""
    m = mundo(tmp_path, 1, fin=200.0)
    Registro(tmp_path, m.reloj.ahora).abrir_ronda()
    m.corre()
    check("PR11", [p["causa"] for _, p in m.pedidas] == ["sin_evidencia"], f"{m.pedidas}")
    check("PR11", m.pedidas[0][0] < m.latidos[0], "a beat before its halt")
    m.fin = 400.0
    m.corre()
    check("PR5", len(m.pedidas) == 1 and m.latidos[-1] > 380, f"{m.pedidas}")


def test_without_a_round_on_the_disk_it_does_not_look(tmp_path: Path) -> None:
    m = mundo(tmp_path, 1, fin=300.0)
    m.reloj.t = 1.0
    reg = Registro(tmp_path, m.reloj.ahora, Disco(m))
    m.bucle = Bucle(Cuaderno(reg, 1), m.reloj, nada)
    m.roto, m.reloj.fin = 100.0, 200.0
    m._servir(Sesion(1, "run", 1.0))
    m.mira()
    check("PR11", m.latidos[0] > 100, f"a beat at {m.latidos[0]} with the disk full")
    check("PR11", any(k.startswith("registro:") for k in m.dichas), f"{m.dichas}")


class Toca(Tareas):
    """A breach at the first look, and none after it."""

    def observar(self) -> Infraccion | None:
        m = self.mundo
        m.p_toque = 0.0 if m.vistas else 1.0
        while (found := super().observar()) is None and m.p_toque:
            pass
        return found


def test_what_is_seen_goes_to_the_base_without_the_disk(tmp_path: Path) -> None:
    """``svc-risk`` is stopped, and the disk fails right after the round was opened: the action
    does not wait for it, and it is in the base within the 30 s and one look at the cases."""
    m = mundo(tmp_path, 1, fin=400.0)
    m.parado = 400.0

    class Falla(Toca):
        def observar(self) -> Infraccion | None:
            found = super().observar()
            if found is not None:
                m.roto = m.reloj.t + 100
            return found

    reg = Registro(tmp_path, m.reloj.ahora, Disco(m))
    m.bucle, m.reloj.fin = Bucle(Cuaderno(reg, 1), m.reloj, nada), 200.0
    tasks = Falla(m, Sesion(1, "run", 0.0))
    m.bucle.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: tasks.cortada))
    m.mira()
    ((seen, _),) = m.vistas
    check("PR6", len(m.pedidas) == 1, f"{m.pedidas}")
    waited = m.pedidas[0][0] - seen
    check("PR6", 30 <= waited < 33, f"its action, after {waited:.1f} s")
    check("PR11", min(m.latidos) > seen + 100, "a beat before it is on the disk")


def test_a_case_ends_as_soon_as_svc_risk_has_evaluated(tmp_path: Path) -> None:
    """Between two rounds the cases are looked at each 2 s."""
    m = mundo(tmp_path, 1, fin=400.0)
    m.reloj.t = 5.0  # its rounds are 5 s after the evaluations
    when: list[float] = []

    class Mira(Toca):
        def desenlace(self, infraccion: Infraccion) -> Any:
            found = super().desenlace(infraccion)
            if found is not None:
                when.append(m.reloj.t)
            return found

    reg = Registro(tmp_path, m.reloj.ahora)
    m.bucle, m.reloj.fin = Bucle(Cuaderno(reg, 1), m.reloj, nada), 60.0
    tasks = Mira(m, Sesion(1, "run", 5.0))
    m.bucle.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: False))
    m.mira()
    check("PR6", len(when) == 1 and 15 <= when[0] < 17.5, f"it knows at {when}")


def test_a_look_that_fails_is_not_a_look(tmp_path: Path) -> None:
    """The set in force cannot be read, for example: without looking there is no beat (§7.7.7)."""
    m = mundo(tmp_path, 1, fin=200.0)

    class Ciego(Tareas):
        def observar(self) -> Infraccion | None:
            if m.reloj.t < 100:
                raise ValueError("there is no way")
            return super().observar()

    reg = Registro(tmp_path, m.reloj.ahora)
    m.bucle, m.reloj.fin = Bucle(Cuaderno(reg, 1), m.reloj, nada), 200.0
    tasks = Ciego(m, Sesion(1, "run", 0.0))
    m.bucle.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: False))
    m.mira()
    check("PR11", 100 < min(m.latidos) < 116, f"the first beat at {min(m.latidos)}")
    check("PR10", any(k.startswith("observar:") for k in m.dichas), f"nobody is told: {m.dichas}")


@pytest.mark.parametrize("confirmada", [False, True])
def test_a_death_in_the_middle_of_an_action(tmp_path: Path, confirmada: bool) -> None:
    """Before or after its COMMIT, the next process finishes the same one (PR5)."""
    m = mundo(tmp_path, 1, fin=400.0)
    reg = Registro(tmp_path, m.reloj.ahora)
    line = reg.anotar("infraccion", {"cuenta": 1, "foto_sha256": reg.guardar_foto(b"x"),
                                     "paradas": ["halt_dd"], "visto": to_rfc3339(T0)})  # fmt: skip

    class Muere(Tareas):
        def actuar(self, peticion: str, photo: str | None) -> str:
            if confirmada:
                super().actuar(peticion, photo)
            raise Muerte

    m.bucle, m.reloj.fin = Bucle(Cuaderno(reg, 1), m.reloj, nada), 200.0
    m.reloj.t = 1.0
    tasks = Muere(m, Sesion(1, "run", 1.0))
    with pytest.raises(Muerte):
        m.bucle.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: False))
    check("PR5", len(m.pedidas) == confirmada, f"{m.pedidas}")
    m.reloj.t = 20.0  # svc-risk has evaluated since then: now its cause would be another one
    m.corre()
    check("PR5", len(m.pedidas) == 1, f"another action, or none: {m.pedidas}")
    lines = [x for x in Registro(tmp_path, m.reloj.ahora).lineas() if x.clase != "alerta"]
    kinds = [x.clase for x in lines]
    check("PR5", kinds == ["infraccion", "actuacion", "resultado"], f"{kinds}")
    check("PR6", lines[1].datos["infraccion"] == line.huella, "of another breach")


def test_a_round_that_cannot_be_closed_has_no_beat(tmp_path: Path) -> None:
    """The disk fails once it was opened, and nothing was seen."""
    m = mundo(tmp_path, 1, fin=200.0)

    class Falla(Tareas):
        def observar(self) -> Infraccion | None:
            if not m.latidos and not m.roto:
                m.roto = m.reloj.t + 50
            return super().observar()

    reg = Registro(tmp_path, m.reloj.ahora, Disco(m))
    m.bucle, m.reloj.fin = Bucle(Cuaderno(reg, 1), m.reloj, nada), 200.0
    tasks = Falla(m, Sesion(1, "run", 0.0))
    m.bucle.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: False))
    m.mira()
    check("PR11", 50 < min(m.latidos) < 66, f"the first beat at {min(m.latidos)}")
    check("PR6", m.pedidas == [], f"the same process closes it: {m.pedidas}")


def test_the_register_of_another_account(tmp_path: Path) -> None:
    clock = RelojFalso().ahora
    reg = Registro(tmp_path, clock)
    reg.anotar("infraccion", {"cuenta": 2, "foto_sha256": reg.guardar_foto(b"x")})
    refused = False
    try:
        Cuaderno(Registro(tmp_path, clock), 1)
    except OtraCuenta:
        refused = True
    check("PR6", refused, "it goes on with the breaches of another account")


def test_a_breach_without_its_snapshot_is_something_lost(tmp_path: Path) -> None:
    """Nobody can repeat it: the owner decides."""
    m = mundo(tmp_path, 1, fin=200.0)
    reg = Registro(tmp_path, m.reloj.ahora)
    line = reg.anotar("infraccion", {"cuenta": 1, "foto_sha256": reg.guardar_foto(b"x"),
                                     "paradas": ["halt_dd"], "visto": to_rfc3339(T0)})  # fmt: skip
    next((tmp_path / "fotos").iterdir()).unlink()
    m.corre()
    lost = {"cuenta": 1, "causa": "sin_evidencia", "origen": line.huella}
    check("PR6", [said for _, said in m.pedidas] == [lost], f"{m.pedidas}")
    m.fin = 400.0
    m.corre()
    kinds = [x.clase for x in Registro(tmp_path, m.reloj.ahora).lineas() if x.clase != "alerta"]
    once = ["infraccion", "actuacion", "resultado"]
    check("PR5", kinds == once, f"the next process does it again: {kinds}")


@pytest.mark.parametrize("como", ESTROPEADAS)
def test_a_breach_whose_snapshot_is_damaged_is_something_lost(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], como: str
) -> None:
    """The process starts all the same, and halts before it beats, once. The other breach goes on
    with its own action, and the checker says which one is damaged (F5E6B-01)."""
    m = mundo(tmp_path, 1, fin=200.0)
    reg = Registro(tmp_path, m.reloj.ahora)
    reg.abrir_ronda()
    lines = [
        reg.anotar("infraccion", {"cuenta": 1, "foto_sha256": reg.guardar_foto(name.encode() * 40),
                                  "paradas": [name], "visto": to_rfc3339(T0)})
        for name in ("halt_dd", "limite_diario")
    ]  # fmt: skip
    reg.cerrar_ronda()
    estropea(tmp_path / "fotos" / f"{lines[0].datos['foto_sha256']}.json.gz", como)
    check("PR8", main(["--registro", str(tmp_path), "verificar"]) == 1, "it says that it holds")
    told = capsys.readouterr().out
    check("PR8", lines[0].huella in told and lines[1].huella not in told, told)
    m.parado = 200.0  # svc-risk evaluates nothing: the other one needs its action
    try:
        m.corre()
    except Exception as error:
        check("PR11", False, f"it does not start: {error!r}")
    lost = {"cuenta": 1, "causa": "sin_evidencia", "origen": lines[0].huella}
    given = [said for _, said in m.pedidas]
    check("PR6", given.count(lost) == 1, f"{given}")
    others = [said["paradas"] for said in given if said != lost]
    check("PR6", others == [["limite_diario"]], f"{given}")
    check("PR11", max(t for t, _ in m.pedidas) < m.latidos[0], "a beat before its halt")
    m.fin = 400.0
    m.corre()
    check("PR5", len(m.pedidas) == 2 and m.latidos[-1] > 380, f"{m.pedidas}")


def test_the_connection_lost_after_it_saw_something(tmp_path: Path) -> None:
    """What it saw is on the disk and its round is closed, without the base (F5E6-05)."""
    m = mundo(tmp_path, 1, p_toque=1.0)
    reg = Registro(tmp_path, m.reloj.ahora, Disco(m))
    loop = Bucle(Cuaderno(reg, 1), m.reloj, nada)
    m.fin = m.reloj.fin = 1000.0

    class Corta(Tareas):
        def desenlace(self, infraccion: Infraccion) -> Any:
            self.cortada = True
            raise psycopg.OperationalError("lost")

    tasks = Corta(m, Sesion(1, "run", 0.0))
    with pytest.raises(ConexionPerdida):
        loop.servir(tasks, Averias(m.reloj, tasks.alertar, lambda: tasks.cortada))
    last = m.ronda()
    check("PR11", last is not None and not last.abierta, "its round stays open")
    check("PR6", len(Registro(tmp_path, m.reloj.ahora).infracciones()) == 1, "it is not written")
