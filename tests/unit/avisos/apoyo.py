"""What the tests of the notices share: a clock that the test moves, a disk that can be cut at any
step, a systemd that says what the test wants, and a Telegram that fails as the real one does."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from psycopg import IsolationLevel

from kbot.avisos import envio, fuentes, telegram
from kbot.avisos.buzon import CARPETAS, Aviso, Buzon
from kbot.avisos.recogida import ESTADO, Ojos, Recogida
from kbot.upload.durable import FileOps

T0 = datetime(2027, 1, 2, 2, 0, 15, tzinfo=UTC)  # with hours before the report of the day
MINUTO = timedelta(minutes=1)
CLAVE = "123456789:AAinventada-para-las-pruebas_0123456789"
CHAT = 987654321
GIB = 1024**3


class Corte(BaseException):
    """The machine goes off. Nothing of the program runs after it."""


@dataclass
class Pasos(FileOps):
    """The steps of every write, one by one. ``antes`` and ``despues`` are called with the number
    of the step and its path; either may raise ``Corte``. Nothing is flushed: a cut here is of the
    program, and the order of the flushes is checked apart."""

    antes: Callable[[int, str, Path], None] = lambda n, what, path: None
    despues: Callable[[int, str, Path], None] = lambda n, what, path: None
    hechos: int = 0
    vistos: list[tuple[str, str]] = field(default_factory=list)

    def _paso(self, what: str, path: Path, do: Callable[[], None]) -> None:
        n, self.hechos = self.hechos, self.hechos + 1
        self.antes(n, what, path)
        do()
        self.vistos.append((what, path.name))
        self.despues(n, what, path)

    def write(self, path: Path, data: bytes) -> None:
        self._paso("write", path, lambda: FileOps.write(self, path, data))

    def fsync_file(self, path: Path) -> None:
        self._paso("fsync_file", path, lambda: None)

    def rename(self, source: Path, target: Path) -> None:
        self._paso("rename", target, lambda: FileOps.rename(self, source, target))

    def fsync_directory(self, directory: Path) -> None:
        self._paso("fsync_directory", directory, lambda: None)


def corta_en(n: int, hecho: bool = False) -> Pasos:
    """Goes off at step ``n``: before it, or once it is done."""

    def off(step: int, what: str, path: Path) -> None:
        if step == n:
            raise Corte(f"{what} {path.name}")

    return Pasos(despues=off) if hecho else Pasos(antes=off)


@dataclass
class Reloj:
    """The instant, and the seconds that the programs count. Waiting moves both."""

    ahora: datetime = T0
    segundos: float = 1000.0

    def pasa(self, seconds: float) -> None:
        self.ahora += timedelta(seconds=seconds)
        self.segundos += seconds


@dataclass
class Peticion:
    at: float  # seconds of the clock when it began
    metodo: str
    campos: dict[str, Any]
    plazo: float  # seconds after which whoever asks stops waiting
    codigo: int | None = None  # None: whoever asked got no answer
    recibida: bool = True  # the message reached the chat

    @property
    def texto(self) -> str:
        return str(self.campos.get("text", ""))


@dataclass
class TelegramFalso:
    """Answers what ``responde`` says for each request, and keeps what came into the chat."""

    reloj: Reloj
    responde: Callable[[Peticion], httpx.Response | Exception] | None = None
    tarda: float = 0.2
    peticiones: list[Peticion] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.startswith(f"/bot{CLAVE}/")
        asked = Peticion(
            self.reloj.segundos, request.url.path.rpartition("/")[2], json.loads(request.content),
            request.extensions["timeout"]["read"],
        )  # fmt: skip
        self.peticiones.append(asked)
        said = bien(asked) if self.responde is None else self.responde(asked)
        self.reloj.pasa(self.tarda)
        if isinstance(said, Exception):
            raise said
        asked.codigo, asked.recibida = said.status_code, said.status_code == 200
        return said

    def cliente(self, clave: str = CLAVE) -> telegram.Telegram:
        return telegram.Telegram(
            clave,
            abre=lambda: httpx.Client(transport=httpx.MockTransport(self)),
            duerme=self.reloj.pasa,
            reloj=lambda: self.reloj.segundos,
        )

    @property
    def mensajes(self) -> list[Peticion]:
        """What the owner has on the phone."""
        return [p for p in self.peticiones if p.metodo == "sendMessage" and p.recibida]

    def avisos(self) -> list[str]:
        """Each one of the notices that arrived, in its order."""
        return [one for p in self.mensajes for one in p.texto.split(envio.ENTRE)]


def bien(asked: Peticion, result: Any = None) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": result or {"message_id": 1}})


def mal(code: int, **more: Any) -> httpx.Response:
    said = {"ok": False, "error_code": code, "description": "lo que sea", **more}
    return httpx.Response(code, json=said)


def espera(seconds: int) -> httpx.Response:
    return mal(429, parameters={"retry_after": seconds})


# -- systemd ---------------------------------------------------------------------------------------

SIEMPRE = fuentes.Unidad(
    nombre="svc-ingest-kraken.service", carga="loaded", archivo="enabled", una_vez=False,
    activo="active", detalle="running", resultado="success", reinicios=0, vuelta="a" * 32,
    lanza=(), desde=T0 - timedelta(days=3), acabo_bien=None,
)  # fmt: skip
RELOJ = replace(
    SIEMPRE, nombre="kbot-backup-kraken.timer", una_vez=False, detalle="waiting",
    lanza=("kbot-backup-kraken.service",),
)  # fmt: skip
TAREA = replace(
    SIEMPRE, nombre="kbot-backup-kraken.service", archivo="static", una_vez=True,
    activo="inactive", detalle="dead", acabo_bien=T0 - timedelta(hours=9),
)  # fmt: skip


def caida(unit: fuentes.Unidad, at: datetime = T0, por: str = "exit-code") -> fuentes.Unidad:
    return replace(unit, activo="failed", detalle="failed", resultado=por, desde=at)


def servidor(*units: fuentes.Unidad, arranque: str = "b1") -> fuentes.Systemd:
    return fuentes.Systemd(units or (SIEMPRE, RELOJ, TAREA), arranque)


def discos(ocupado: float = 30.0) -> dict[str, fuentes.Disco]:
    return {ruta: fuentes.Disco(ocupado, 40 * GIB) for ruta in fuentes.DISCOS}


# -- the base --------------------------------------------------------------------------------------


@dataclass
class Fila:
    seq: int
    clave: str
    dicho: dict[str, Any]
    at: datetime
    quien: str  # the transaction that wrote it
    tipo: str = "alerta"
    simbolo: str | None = None
    vista: bool = False  # everybody sees it


@dataclass
class BaseFalsa:
    """``ops.events`` as each query would see it. Who writes has the lock of the table, then takes
    its number, and has the lock until what it wrote is seen by everybody."""

    base: str = "7312345:16384"
    filas: list[Fila] = field(default_factory=list)
    escriben: set[str] = field(default_factory=set)
    bloqueos: tuple[str, ...] = ()
    siguiente: int = 1
    antes: Callable[[str], None] = lambda query: None  # of each query: other people write
    abiertas: int = 0
    preguntas: list[str] = field(default_factory=list)

    def escribe(self, clave: str, at: datetime, quien: str = "", **more: Any) -> Fila:
        """Inserts one; with a name of its transaction, it is not seen until ``acaba``."""
        said = more.pop("dicho", {"gravedad": "critica", "que": f"x:{clave}", "error": clave})
        row = Fila(self.siguiente, f"prueba:{clave}", said, at, quien, vista=not quien, **more)
        self.siguiente += 1
        self.filas.append(row)
        if quien:
            self.escriben.add(quien)
        return row

    def se_ve(self, quien: str) -> None:
        for row in self.filas:
            row.vista = row.vista or row.quien == quien

    def acaba(self, quien: str) -> None:
        self.se_ve(quien)
        self.escriben.discard(quien)

    def conecta(self) -> Any:
        self.abiertas += 1
        return Conexion(self)


@dataclass
class Conexion:
    de: BaseFalsa
    isolation_level: Any = None
    read_only: Any = None
    filas: list[tuple[Any, ...]] = field(default_factory=list)

    def close(self) -> None:
        self.de.abiertas -= 1

    def execute(self, query: str, values: dict[str, Any] | None = None) -> Conexion:
        assert self.read_only is True and self.isolation_level == IsolationLevel.READ_COMMITTED
        self.de.antes(query)
        self.de.preguntas.append(query)
        seen = [f for f in self.de.filas if f.vista]
        given = values or {}
        self.filas = {
            fuentes.LIMITES: lambda: [],
            fuentes.ESTA: lambda: [(self.de.base,)],
            fuentes.PISO: lambda: [
                (max((f.seq for f in seen if f.at < given["desde"]), default=0),)
            ],
            fuentes.HASTA: lambda: [(max((f.seq for f in seen), default=0),)],
            fuentes.ESCRIBEN: lambda: [(name,) for name in sorted(self.de.escriben)],
            fuentes.ALERTAS: lambda: [
                (f.seq, f.clave, json.dumps(f.dicho), f.simbolo, f.at)
                for f in seen
                if f.tipo == "alerta" and f.seq > given["piso"] and f.seq not in given["vistas"]
            ][: fuentes.DE_UNA],
            fuentes.BLOQUEOS: lambda: [
                (json.dumps({"evaluacion": {"account_blocks": list(self.de.bloqueos)}}),)
            ],
        }[query]()
        return self

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.filas[0] if self.filas else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.filas


# -- the two programs ------------------------------------------------------------------------------


@dataclass
class Mundo:
    """The folders, and what is around. Each pass is a program that begins from nothing."""

    raiz: Path
    reloj: Reloj = field(default_factory=Reloj)
    systemd: fuentes.Systemd | Exception = field(default_factory=servidor)
    discos: dict[str, fuentes.Disco] | Exception = field(default_factory=discos)
    ojos: Ojos = field(default_factory=Ojos)
    telegram: TelegramFalso = field(init=False)
    deben: dict[str, str] = field(default_factory=dict)  # the notices that were saved: name, text

    def __post_init__(self) -> None:
        self.telegram = TelegramFalso(self.reloj)
        for name in (*(f"buzon/{folder}" for folder in CARPETAS), "estado", "run"):
            (self.raiz / name).mkdir(parents=True, exist_ok=True)

    @property
    def buzon(self) -> Buzon:
        return Buzon(self.raiz / "buzon", self.raiz / "estado")

    def recoge(self, ops: FileOps | None = None) -> Recogida:
        """One pass of the one that looks. What it saved is noted, also if it was cut after."""
        ops = ops or Pasos()
        state = self.raiz / "estado"
        eyes = replace(
            self.ojos, systemd=lambda: _da(self.systemd), discos=lambda: _da(self.discos),
            memoria=lambda: 3 * GIB,
        )  # fmt: skip
        done = Recogida(Buzon(self.raiz / "buzon", state, ops), state, eyes)
        try:
            done.pasada(self.reloj.ahora)
        finally:
            self.apunta()
        return done

    def apunta(self) -> None:
        """What is saved as to be told, and what is in the mailbox."""
        try:
            saved = json.loads((self.raiz / "estado" / ESTADO).read_text("utf-8"))["salida"]
        except FileNotFoundError:
            saved = []
        told = [Aviso.de(json.dumps(one).encode()) for one in saved]
        told += [
            self.buzon.lee(name, folder)
            for folder in CARPETAS
            for name in self.buzon.nombres(folder)
            if name not in self.deben
        ]
        self.deben |= {one.nombre: one.texto for one in told}

    def envia(self, ops: FileOps | None = None) -> bool:
        """One pass of the one that sends."""
        box = Buzon(self.raiz / "buzon", ops=ops or Pasos())
        return envio.Envio(box, self.telegram.cliente(), CHAT, self.raiz / "run").pasada(
            self.reloj.ahora
        )

    def con_cuenta(self, resumenes: bool = False) -> BaseFalsa:
        """The simulated is installed: there is an account to look at."""
        base = BaseFalsa()
        folder = self.raiz / "resumen" if resumenes else None
        if folder is not None:
            folder.mkdir(exist_ok=True)
        self.ojos = Ojos(conectar=base.conecta, cuenta=1, resumenes=folder)
        return base

    def minuto(self, n: int = 1) -> None:
        """Both, as the timers start them."""
        for _ in range(n):
            self.recoge()
            self.reloj.pasa(20)
            self.envia()
            self.reloj.pasa(40)

    def en(self, folder: str) -> dict[str, str]:
        return {name: self.buzon.lee(name, folder).texto for name in self.buzon.nombres(folder)}


def _da[T](what: T | Exception) -> T:
    if isinstance(what, Exception):
        raise what
    return what


def primeras(textos: Iterable[str]) -> list[str]:
    return [text.partition("\n")[0] for text in textos]
