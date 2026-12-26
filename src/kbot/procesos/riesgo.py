"""``svc-risk`` (``02`` §7.7.4): two cadences in one thread, the evaluations of the bridge, each
15 s, and the requests, each 250 ms.

What goes first, each time that the loop is free:

1. **the evaluation of the bridge** when its instant comes. One that is not made in time is lost,
   and the next is the one of the grid: never a late one. Four lost in a row are told;
2. **the exits** that are not decided, the ones that can be tried now;
3. **the entries**, and none from 2 s before the evaluation;
4. **the rest**, one thing each time: once per lap what expired, the start, the evaluation of the
   account and the beat; and from 8 s before the next evaluation, what it needs in memory and
   the audit.

**What goes on waiting is tried many times, and never stops what comes after it** (F5E6A-02). Only
the first attempt of an exit goes before everything but the bridge. After any attempt, one thing
of the rest goes before the next one; between two that an exit repeats, one of an entry; and among
the exits, or the entries, first the ones never tried, and then the one that waits since longest.

**The evaluation of the account** waits until the account is whole, and looks at it every 250 ms.
At 3 s it is made as it is, which the G18 lets do little; and still another one, when it is whole.

**The first evaluation** of a session waits up to 60 s for a beat of the watchdog after it began,
so that what the watchdog had pending comes in before; and no request is decided before it."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Literal, Protocol

from kbot.capa.captura import Par
from kbot.procesos.comun import VIVO, Averias, Reloj
from kbot.puente.calendario import Calendario

MIRADA_S: Final = 0.25
REINTENTO_S: Final = 1.0  # of a request that failed
PRONTO_S: Final = 0.01  # the base says that the instant has not come yet
ESPERA_WATCHDOG_S: Final = 60.0
A_MEDIAS_S: Final = 3.0  # [R] how long the evaluation of the account waits for it to be whole
PREPARAR: Final = timedelta(seconds=8)
SIN_ENTRADAS: Final = timedelta(seconds=2)
AUDITADAS: Final = 100  # evaluations in each lap, at most
PERDIDAS: Final = 4  # in a row: one minute without the bridge

Puente = Literal["hecha", "pronto", "perdida"]


@dataclass(frozen=True)
class Solicitud:
    """A request without its decision, nor its refusal."""

    intencion: str
    clase: str
    sha256: str
    par: Par
    plazo: datetime | None  # only an entry has it

    @property
    def entrada(self) -> bool:
        return self.clase == "entrada"


class Tareas(Protocol):
    """What the loop calls, each thing in its own transaction (``tareas_riesgo``)."""

    def puente(self, e: datetime) -> Puente: ...

    def preparar(self, e: datetime) -> int:
        """One more thing of what ``e`` needs in memory. How many are still missing."""

    def solicitudes(self) -> Sequence[Solicitud]:
        """The exits first and then the entries, the nearest deadline first."""

    def decidir(self, solicitud: Solicitud) -> None:
        """An attempt: it may be still waiting after it."""

    def watchdog(self) -> bool:
        """Whether it beat after this session began."""

    def medias(self) -> bool:
        """Whether the account is half settled."""

    def barrer(self) -> None: ...

    def arrancar(self) -> bool:
        """Whether the start is complete."""

    def evaluar(self) -> bool:
        """False if it saw the account half settled: then, once more in this lap."""

    def auditar(self) -> bool:
        """Of one more evaluation. False if there was none."""

    def perdidas(self, desde: datetime) -> None:
        """Tells that the bridge has been without evaluations since ``desde``."""

    def latir(self, estado: str) -> None: ...


@dataclass
class Vuelta:
    """What is done of a lap, which goes from an evaluation of the bridge to the next one."""

    inicio: float
    barrida: bool = False
    tope: bool = False  # evaluated half settled, after waiting for it
    entera: bool = False
    latida: bool = False
    faltan: bool = True  # of what the next evaluation needs in memory
    auditadas: int = 0  # AUDITADAS when there is nothing left
    mirada: float = float("-inf")  # the last look at whether the account is whole


@dataclass
class Bucle:
    tareas: Tareas
    reloj: Reloj
    averias: Averias
    calendario: Calendario
    avisar: Callable[[str], None]
    e: datetime = field(init=False)  # the next evaluation of the bridge
    vuelta: Vuelta = field(init=False)
    inicio: float = field(init=False)
    evaluada: bool = False  # the account, once at least in this session
    completo: bool = False  # the start
    debe: bool = False  # after an attempt, one thing of the rest goes before the next
    cede: bool = False  # an exit repeated its attempt: an entry goes before the next one
    cargando: bool = True  # something may be missing in memory: at the start, and after a lost one
    perdidas: int = 0
    primera_perdida: datetime | None = None
    probadas: dict[str, float] = field(default_factory=dict)  # when each request may be tried

    def __post_init__(self) -> None:
        self.e = self.calendario.nominal_desde(self.reloj.ahora())
        self.inicio = self.reloj.tic()
        self.vuelta = Vuelta(self.inicio)

    def servir(self) -> None:
        while not self.reloj.parado():
            self.turno()

    def turno(self) -> None:
        """The next thing to do, or a wait if there is none."""
        if self.e - self.reloj.ahora() > self.calendario.cadencia:  # the clock went back
            self.e = self.calendario.nominal_desde(self.reloj.ahora())
        if self._toca_puente():
            self._puente()
            return
        request = self._siguiente()
        if self._toca_puente():
            return  # a reading takes its time too
        if request is not None and (not self.debe or self._primera_salida(request)):
            self._decidir(request)
            self.debe = True
            self.avisar(VIVO)
            return
        self.debe = False
        if not self._resto() and request is None:
            left = (self.e - self.reloj.ahora()).total_seconds()
            self.reloj.dormir(max(PRONTO_S, min(MIRADA_S, left)))
        self.avisar(VIVO)

    # -- the bridge -------------------------------------------------------------------------------

    def _toca_puente(self) -> bool:
        return self.reloj.ahora() >= self.e

    def _puente(self) -> None:
        e, now, every = self.e, self.reloj.ahora(), self.calendario.cadencia
        following = e + every
        found: Puente | None = "perdida"
        if now > e + self.calendario.tolerancia:
            # what passed while it could not is lost, however much it is
            reachable = self.calendario.nominal_desde(now - self.calendario.tolerancia)
            following = max(following, reachable)
        else:
            found = self.averias.intentar("puente", 0.0, lambda: self.tareas.puente(e))
        if found == "pronto":
            self.reloj.dormir(PRONTO_S)
            return
        if found == "hecha":
            self.perdidas, self.primera_perdida, self.cargando = 0, None, False
        else:
            before, self.cargando = self.perdidas, True
            self.perdidas += (following - e) // every
            self.primera_perdida = since = self.primera_perdida or e
            if before < PERDIDAS <= self.perdidas:
                self.averias.intentar("perdidas", 0.0, lambda: self.tareas.perdidas(since))
        self.e, self.vuelta = following, Vuelta(self.reloj.tic())

    # -- the requests -----------------------------------------------------------------------------

    def _siguiente(self) -> Solicitud | None:
        """The one to try now, if there is any."""
        if not self.evaluada:
            return None
        found = self.averias.intentar("solicitudes", 0.0, self.tareas.solicitudes) or ()
        known = {r.intencion for r in found}
        self.probadas = {i: t for i, t in self.probadas.items() if i in known}
        now, entries = self.reloj.tic(), self.reloj.ahora() < self.e - SIN_ENTRADAS
        since = {r.intencion: self.probadas.get(r.intencion, float("-inf")) for r in found}
        could = [r for r in found if since[r.intencion] <= now and (entries or not r.entrada)]
        first = min(could, key=lambda r: (r.entrada, since[r.intencion]), default=None)
        if first is None or self._primera_salida(first) or not self.cede:
            return first
        return min(could, key=lambda r: (not r.entrada, since[r.intencion]))

    def _primera_salida(self, request: Solicitud) -> bool:
        return not request.entrada and request.intencion not in self.probadas

    def _decidir(self, request: Solicitud) -> None:
        que = f"solicitud:{request.intencion}"
        self.cede = not request.entrada and not self._primera_salida(request)
        self.averias.intentar(que, REINTENTO_S, lambda: self.tareas.decidir(request), request.par)
        failed = self.averias.espera(que)
        self.probadas[request.intencion] = self.reloj.tic() + (REINTENTO_S if failed else MIRADA_S)

    # -- the rest ---------------------------------------------------------------------------------

    def _resto(self) -> bool:
        """One thing, if there is any to do now."""
        lap = self.vuelta
        if not lap.barrida:
            lap.barrida = True
            self.averias.intentar("barrido", 0.0, self.tareas.barrer)
            return True
        if not lap.entera and self._toca_evaluar(lap):
            return True
        now = self.reloj.ahora()
        if now >= self.e:
            return True  # looking at the account took its time
        if not lap.latida and (lap.entera or lap.tope):
            lap.latida = True
            state = "sana" if self.completo else "arrancando"
            self.averias.intentar("latido", 0.0, lambda: self.tareas.latir(state))
            return True
        near = now >= self.e - PREPARAR
        if lap.faltan and (near or self.cargando) and not self.averias.espera("preparar"):
            e = self.e
            missing = self.averias.intentar(
                "preparar", REINTENTO_S, lambda: self.tareas.preparar(e)
            )
            if missing is not None:
                self.cargando = missing > 0
                lap.faltan = missing > 0 or not near  # near, once more: with what came meanwhile
            return True
        if near and lap.auditadas < AUDITADAS and now < self.e - SIN_ENTRADAS:
            more = self.averias.intentar("auditoria", 0.0, self.tareas.auditar)
            lap.auditadas = lap.auditadas + 1 if more else AUDITADAS
            return True
        return False

    def _toca_evaluar(self, lap: Vuelta) -> bool:
        """The evaluation of the account, if it can be made now; or a look at whether it can."""
        now = self.reloj.tic()
        if now - lap.mirada < MIRADA_S or self.averias.espera("cuenta"):
            return False
        lap.mirada = now
        if not self.evaluada and now - self.inicio < ESPERA_WATCHDOG_S:
            alive = self.averias.intentar("watchdog", 0.0, self.tareas.watchdog)
            if not alive:
                return False
        half = self.averias.intentar("medias", 0.0, self.tareas.medias)
        if half is not False and (lap.tope or now - lap.inicio < A_MEDIAS_S):
            return False
        if not self.completo:
            self.completo = bool(self.averias.intentar("arranque", 0.0, self.tareas.arrancar))
        if self._toca_puente():
            return True  # what goes before took its time
        whole = self.averias.intentar("cuenta", REINTENTO_S, self.tareas.evaluar)
        if whole is not None:
            self.evaluada = True
            lap.entera, lap.tope = whole, True
        return True


__all__ = ["Bucle", "Puente", "Solicitud", "Tareas"]
