"""What is looked at each minute (``02`` §13.3.3): the units of systemd, the disks and, if there is
an account, its alerts and its blocks.

Each source has a part that reads and a part that says what that means, which is pure. They write
nothing anywhere, and the connection to the base is of reading only."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import psycopg

from kbot.avisos import textos
from kbot.avisos.temas import SIN_LEER, Condicion, Hecho, Vista
from kbot.core.clock import from_rfc3339, to_rfc3339

SYSTEMD, BASE, DISCO, RESUMEN, FUENTES = "systemd", "base", "disco", "resumen", "fuentes"

# -- the units -----------------------------------------------------------------------------------

PATRONES: Final = ("kbot*", "svc-*", "srv-kbot*", "postgresql@*")
CAMPOS: Final = (
    "Id", "Names", "LoadState", "UnitFileState", "Type", "RemainAfterExit", "ActiveState",
    "SubState", "Result", "NRestarts", "InvocationID", "Triggers", "StateChangeTimestamp",
    "ExecMainExitTimestamp", "ExecMainStatus",
)  # fmt: skip
AL_ARRANCAR: Final = ("enabled", "enabled-runtime", "generated")  # of UnitFileState
DE_CAMINO: Final = ("activating", "deactivating", "reloading", "refreshing", "maintenance")
SIGNOS: Final[Mapping[str, str]] = {
    "exit-code": "acabó con un error",
    "timeout": "tardó más de lo que puede tardar",
    "oom-kill": "el servidor se quedó sin memoria",
    "signal": "lo cerraron a la fuerza",
    "core-dump": "el programa se rompió",
    "watchdog": "dejó de responder",
    "start-limit-hit": "se ha caído demasiadas veces seguidas",
}
PREGUNTA_S: Final = 10.0  # seconds for systemd to answer
ARRANQUE: Final = Path("/proc/sys/kernel/random/boot_id")


@dataclass(frozen=True, slots=True)
class Unidad:
    nombre: str
    carga: str
    archivo: str  # whether it is enabled
    una_vez: bool  # it runs and ends: being inactive is its rest
    activo: str
    detalle: str
    resultado: str
    reinicios: int
    vuelta: str  # its InvocationID
    lanza: tuple[str, ...]  # what a timer, or a path, starts
    desde: datetime | None
    acabo_bien: datetime | None  # when its program ended the last time, if it was well

    @property
    def habilitada(self) -> bool:
        """It has to be up since the server starts. The disks of ``fstab`` and the clusters of
        PostgreSQL are not enabled by anybody: they are generated."""
        return self.archivo in AL_ARRANCAR


@dataclass(frozen=True, slots=True)
class Systemd:
    unidades: tuple[Unidad, ...]
    arranque: str  # of the server: another one each time that it starts

    @property
    def habilitadas(self) -> frozenset[str]:
        return frozenset(u.nombre for u in self.unidades if u.habilitada)

    @property
    def lanzadas(self) -> frozenset[str]:
        """What the enabled timers and paths start, which is enabled nowhere (F7E1-02)."""
        return frozenset(name for u in self.unidades if u.habilitada for name in u.lanza)

    @property
    def vigiladas(self) -> frozenset[str]:
        return self.habilitadas | self.lanzadas


def _systemctl(*orden: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed orders, and without a shell
        ["/usr/bin/systemctl", *orden],
        capture_output=True, check=True, timeout=PREGUNTA_S, text=True,
    ).stdout  # fmt: skip


def lee_systemd(pregunta: Callable[..., str] = _systemctl, arranque: Path = ARRANQUE) -> Systemd:
    """Those that are enabled, by their names: one that nobody has asked for yet is not in memory.
    Those in memory, by pattern: there stays one that fails, whoever started it. And what the
    timers and the paths start, by their names again."""
    listed = pregunta("list-unit-files", "--state=enabled", "--no-legend", "--plain", *PATRONES)
    names = {line.split()[0] for line in listed.splitlines() if line.strip()}
    enabled = sorted(name for name in names if "@." not in name)
    if not enabled:
        raise ValueError("systemd no da ninguna unidad habilitada")
    show = ("show", "--timestamp=unix", f"--property={','.join(CAMPOS)}")
    units, said = unidades_de(pregunta(*show, *enabled, *PATRONES))
    started = Systemd(units, "").lanzadas - said
    if started:
        more, more_said = unidades_de(pregunta(*show, *sorted(started)))
        units, said = (*units, *more), said | more_said
    missing = {*enabled, *started} - said
    if missing:
        raise ValueError(f"systemd no dice nada de {min(missing)}")
    return Systemd(units, arranque.read_text(encoding="ascii").strip())


def unidades_de(dicho: str) -> tuple[tuple[Unidad, ...], frozenset[str]]:
    """The answer of ``systemctl show``, a block of ``Field=value`` for each unit, and the names
    that they answer to."""
    found, names = {}, set()
    for block in dicho.split("\n\n"):
        said = dict(line.partition("=")[::2] for line in block.splitlines() if "=" in line)
        if not said:
            continue
        names.update((said["Id"], *said.get("Names", "").split()))
        # By its own code too: «reset-failed» takes the failure away from the result.
        well = said.get("Result") == "success" and said.get("ExecMainStatus") == "0"
        found[said["Id"]] = Unidad(
            nombre=said["Id"],
            carga=said["LoadState"],
            archivo=said["UnitFileState"],
            una_vez=said.get("Type") == "oneshot" and said.get("RemainAfterExit") != "yes",
            activo=said["ActiveState"],
            detalle=said["SubState"],
            resultado=said.get("Result", ""),
            reinicios=int(said.get("NRestarts") or 0),
            vuelta=said.get("InvocationID", ""),
            lanza=tuple(said.get("Triggers", "").split()),
            desde=_instante(said.get("StateChangeTimestamp", "")),
            acabo_bien=_instante(said.get("ExecMainExitTimestamp", "")) if well else None,
        )
    return tuple(found[name] for name in sorted(found)), frozenset(names)


def _instante(said: str) -> datetime | None:
    return datetime.fromtimestamp(int(said[1:]), UTC) if said.startswith("@") else None


def como_esta(unidad: Unidad, vigilada: bool) -> str | None:
    """Why it is wrong, ``''`` if it is right, and None while it is on its way to be one or the
    other: how a job that failed is doing now is not known until it ends. ``vigilada``: it is
    enabled, or a timer starts it."""
    if unidad.carga != "loaded" and vigilada:
        return f"no se puede cargar ({textos.limpio(unidad.carga, 40)})"
    if unidad.activo == "failed":
        return SIGNOS.get(unidad.resultado, f"falló ({textos.limpio(unidad.resultado, 40)})")
    if unidad.detalle.startswith("auto-restart"):
        return "se cae y se vuelve a levantar"
    if unidad.activo in DE_CAMINO:
        return None
    if unidad.habilitada and unidad.activo != "active" and not unidad.una_vez:
        return "está parado"
    return ""


def _mala(unidad: Unidad, por_que: str) -> Condicion:
    """What lives all the time sounds; a job that runs and ends can wait for the morning."""
    name = textos.nombre(unidad.nombre)
    vive = not unidad.una_vez and unidad.nombre.endswith((".service", ".mount"))
    what = "Ha dejado de funcionar" if vive else "Ha fallado"
    return Condicion(
        f"{SYSTEMD}:{unidad.nombre}", "critica" if vive else "aviso",
        f"{what}: {name}.\nMotivo: {por_que}.\n{textos.DILO}", f"Ya funciona otra vez: {name}.",
        desde=unidad.desde,
    )  # fmt: skip


def ve_systemd(visto: Systemd, memoria: dict[str, Any], at: datetime) -> Vista:
    """``memoria`` keeps how many times systemd has lifted each unit, which ones are enabled, and
    which start of the server this is."""
    bad: list[Condicion] = []
    unknown: set[str] = set()
    facts: list[Hecho] = []
    before, lifts = memoria.get("reinicios", {}), {}
    enabled, watched = visto.habilitadas, visto.vigiladas
    for unit in visto.unidades:
        why = como_esta(unit, unit.nombre in watched)
        if why is None:
            unknown.add(f"{SYSTEMD}:{unit.nombre}")
        elif why:
            bad.append(_mala(unit, why))
        lifts[unit.nombre] = unit.reinicios
        # A unit started by hand begins to count again. One that was not known says nothing.
        if unit.reinicios > before.get(unit.nombre, unit.reinicios):
            facts.append(Hecho(
                f"reinicio:{unit.nombre}:{unit.vuelta}:{unit.reinicios}", f"reinicio:{unit.nombre}",
                "aviso", unit.desde or at,
                f"Se ha caído y se ha vuelto a levantar solo: {textos.nombre(unit.nombre)}."
                f"\n{textos.ESPERA}",
            ))  # fmt: skip
    started = memoria.get("arranque")
    if started is not None and started != visto.arranque:
        facts.append(Hecho(
            f"arranque:{visto.arranque}", "arranque", "aviso", at,
            f"El servidor se ha reiniciado.\n{textos.ESPERA}",
        ))  # fmt: skip
    were = memoria.get("habilitadas")
    if were is not None and set(were) != enabled:
        facts.append(_cambio(frozenset(were), enabled, at))
    memoria["reinicios"], memoria["habilitadas"] = lifts, sorted(enabled)
    memoria["arranque"] = visto.arranque
    return Vista(SYSTEMD, tuple(bad), frozenset(unknown), tuple(facts))


def _cambio(antes: frozenset[str], ahora: frozenset[str], at: datetime) -> Hecho:
    lines = ["Ha cambiado lo que tiene que estar en marcha en el servidor."]
    for what, names in (("Ya no está", antes - ahora), ("Nuevo", ahora - antes)):
        lines += [f"{what}: {textos.nombre(name)}." for name in sorted(names)]
    lines.append("Qué hacer: nada, si se acaba de instalar algo. Si no, díselo a Claude.")
    return Hecho(f"habilitadas:{to_rfc3339(at)}", "habilitadas", "aviso", at, "\n".join(lines))


# -- the disks -----------------------------------------------------------------------------------

DISCOS: Final[Mapping[str, str]] = {
    "/": "el disco del sistema",
    "/srv/kbot": "el disco de los datos",
}
OCUPADO: Final = (("critica", 90.0), ("aviso", 80.0))
HOLGURA: Final = 2.0  # points below, it is over


@dataclass(frozen=True, slots=True)
class Disco:
    ocupado: float  # per cent
    libre: int  # bytes


def lee_discos(rutas: Iterable[str] = DISCOS) -> dict[str, Disco]:
    out = {}
    for ruta in rutas:
        used = shutil.disk_usage(ruta)
        out[ruta] = Disco(100 * used.used / (used.used + used.free), used.free)
    return out


def ve_discos(discos: Mapping[str, Disco], malas: Collection[str]) -> Vista:
    """``malas``: what was wrong before, that is over a little below where it began."""
    bad = []
    for ruta, disk in sorted(discos.items()):
        for level, top in OCUPADO:
            key = f"{DISCO}:{level}:{ruta}"
            if disk.ocupado >= top - (HOLGURA if key in malas else 0):
                name = DISCOS.get(ruta, ruta)
                bad.append(Condicion(
                    key, level,  # type: ignore[arg-type]
                    f"Se está llenando {name}: {disk.ocupado:.0f} % ocupado,"
                    f" quedan {textos.gigas(disk.libre)}.\n{textos.DILO}",
                    f"Vuelve a haber sitio en {name}.",  # without a number: it is not seen yet
                    plazo=timedelta(0),
                ))  # fmt: skip
    return Vista(DISCO, tuple(bad))


def memoria_libre(archivo: Path = Path("/proc/meminfo")) -> int | None:
    """Bytes that programs can still take."""
    try:
        said = dict(line.partition(":")[::2] for line in archivo.read_text().splitlines())
        return int(said["MemAvailable"].split()[0]) * 1024
    except (OSError, KeyError, ValueError):
        return None


# -- the base ------------------------------------------------------------------------------------

ATRAS: Final = timedelta(days=1)  # how far back it begins if what was told is not known
DE_UNA: Final = 500  # alerts in a reading
# A base where somebody holds a table answers that it cannot, and keeps no connection waiting.
LIMITES: Final = "SET LOCAL statement_timeout = '4s'"
ESTA: Final = """
SELECT (SELECT c.system_identifier FROM pg_catalog.pg_control_system() c)::text || ':'
    || (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = current_database())::text
"""
PISO: Final = """
SELECT coalesce(max(e.seq), 0) FROM ops.events e
WHERE e.consumer = 'alertas' AND e.recorded_at < %(desde)s
"""
# An alert takes its number and its instant one after the other, and is seen when its transaction
# ends. So the first floor is put some time before, where no number of those that matter can be;
# those of that while are told too.
ANTES: Final = timedelta(minutes=10)
HASTA: Final = "SELECT coalesce(max(e.seq), 0) FROM ops.events e WHERE e.consumer = 'alertas'"
# Whoever inserts has this lock before the number of its row exists, and until what it wrote is
# seen by everybody.
ESCRIBEN: Final = """
SELECT DISTINCT l.virtualtransaction FROM pg_catalog.pg_locks l
WHERE l.locktype = 'relation' AND l.relation = 'ops.events'::regclass
  AND l.database = (SELECT d.oid FROM pg_catalog.pg_database d WHERE d.datname = current_database())
  AND l.mode = 'RowExclusiveLock'
"""
# The trades have the same consumer; they are told apart (F7-E2).
ALERTAS: Final = f"""
SELECT e.seq, e.dedupe_key, e.payload, e.symbol, e.recorded_at FROM ops.events e
WHERE e.consumer = 'alertas' AND e.kind NOT IN ('fill_recorded', 'position_closed')
  AND e.seq > %(piso)s AND e.seq <> ALL (%(vistas)s)
ORDER BY e.seq LIMIT {DE_UNA}
"""  # noqa: S608 - only the constant above
BLOQUEOS: Final = """
SELECT e.record FROM trading.risk_evaluations e
WHERE e.paper_account_id = %(cuenta)s ORDER BY e.seq DESC LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class Alerta:
    numero: int
    clave: str
    dicho: Mapping[str, Any]
    simbolo: str | None
    at: datetime


@dataclass(frozen=True, slots=True)
class Lectura:
    """Of the alerts, in this order: the highest number, who is writing, and what is not told."""

    base: str  # of which cluster, and which database: a restored one is another
    piso: int  # where it was read from
    hasta: int
    escriben: frozenset[str]
    alertas: tuple[Alerta, ...]

    @property
    def completa(self) -> bool:
        return len(self.alertas) < DE_UNA


def abre(conectar: Callable[[], psycopg.Connection]) -> psycopg.Connection:
    """To look, and nothing else: each query sees what was confirmed when it begins, which is what
    the floor of the alerts rests on."""
    conn = conectar()
    try:
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        conn.read_only = True
        conn.execute(LIMITES)
    except BaseException:
        conn.close()
        raise
    return conn


def lee_alertas(conn: psycopg.Connection, memoria: Mapping[str, Any], ahora: datetime) -> Lectura:
    """``memoria`` says from when on, ``desde``, until something has been read; and then, up to
    where. Another base is read from a day back: what was told of it is not known."""
    base = str(_uno(conn, ESTA))
    if memoria.get("base") == base:
        piso, seen = int(memoria["piso"]), [int(n) for n in memoria["vistas"]]
    else:
        desde = from_rfc3339(memoria["desde"]) if "desde" in memoria else ahora - ATRAS
        piso, seen = int(_uno(conn, PISO, {"desde": desde - ANTES})), []
    hasta = int(_uno(conn, HASTA))
    escriben = frozenset(str(name) for (name,) in conn.execute(ESCRIBEN).fetchall())
    rows = conn.execute(ALERTAS, {"piso": piso, "vistas": seen}).fetchall()
    alerts = tuple(Alerta(n, key, json.loads(said), sym, at) for n, key, said, sym, at in rows)
    return Lectura(base, piso, hasta, escriben, alerts)


def lee_bloqueos(conn: psycopg.Connection, cuenta: int) -> tuple[str, ...]:
    row = conn.execute(BLOQUEOS, {"cuenta": cuenta}).fetchone()
    return () if row is None else tuple(json.loads(row[0])["evaluacion"]["account_blocks"])


def _uno(conn: psycopg.Connection, query: str, values: Mapping[str, Any] | None = None) -> Any:
    row = conn.execute(query, values).fetchone()
    if row is None:
        raise ValueError("la base no contesta nada")
    return row[0]


def ve_base(leidas: Lectura | None, bloqueos: Iterable[str], memoria: dict[str, Any]) -> Vista:
    """The blocks are conditions, and so the alerts that they come and go are left out. None: the
    alerts have not been looked at, and stay where they are."""
    facts = []
    for alert in () if leidas is None else leidas.alertas:
        if "bloqueo" in alert.dicho:
            continue
        kind, text = textos.alerta(alert.clave, alert.dicho, alert.simbolo)
        level = textos.nivel_de(kind, alert.dicho)
        facts.append(Hecho(f"alerta:{alert.clave}", kind, level, alert.at, text))
    if leidas is not None:
        _apunta(leidas, memoria)
    return Vista(BASE, tuple(_bloqueo(code) for code in bloqueos), hechos=tuple(facts))


def _apunta(leidas: Lectura, memoria: dict[str, Any]) -> None:
    """Below the floor nobody looks again (F7E1-01). It goes up to the highest number that was
    seen once none of those that were writing then is still writing, and nothing was left unread;
    until then, what was read above it is noted one by one."""
    same = memoria.get("base") == leidas.base
    seen = {*(memoria["vistas"] if same else ()), *(alert.numero for alert in leidas.alertas)}
    mark = (memoria.get("marca") if same else None) or {
        "hasta": leidas.hasta, "escriben": sorted(leidas.escriben),
    }  # fmt: skip
    piso = leidas.piso
    if leidas.completa and leidas.escriben.isdisjoint(mark["escriben"]):
        piso, mark = max(piso, mark["hasta"]), None
    memoria.clear()
    memoria |= {
        "base": leidas.base, "piso": piso, "vistas": sorted(n for n in seen if n > piso),
        "marca": mark,
    }  # fmt: skip


def _bloqueo(code: str) -> Condicion:
    unknown = f"El bot no abre operaciones: «{textos.limpio(code, 80)}»."
    level, minutes, what, do = textos.BLOQUEOS.get(code, ("aviso", 15, unknown, textos.DILO))
    return Condicion(
        f"{BASE}:{code}", level, f"{what}\n{do}", f"Ya no pasa: {what}", timedelta(minutes=minutes)
    )


# -- the summary of the simulated ------------------------------------------------------------------


def ve_resumen(carpeta: Path, dia: date) -> tuple[Vista, str | None]:
    """Whether the summary of ``dia`` (§7.7.9) is there, and what it says."""
    path = carpeta / f"{dia.isoformat()}.txt"
    try:
        return Vista(RESUMEN), path.read_text(encoding="utf-8")
    except FileNotFoundError:
        told = f"No está el resumen del simulado del {dia.day}/{dia.month}.\n{textos.DILO}"
        good = "Vuelve a haber resumen diario del simulado."
        missing = Condicion(f"{RESUMEN}:falta", "aviso", told, good, plazo=timedelta(0))
        return Vista(RESUMEN, (missing,)), None


# -- a source that does not answer ---------------------------------------------------------------

QUE: Final[Mapping[str, str]] = {
    SYSTEMD: "No se puede saber si las piezas del bot están en marcha.",
    BASE: "No se puede leer la base de datos del simulado.",
    DISCO: "No se puede saber cuánto sitio queda en los discos.",
    RESUMEN: "No se puede leer el resumen del simulado.",
}


def ve_fuentes(fallos: Mapping[str, str]) -> Vista:
    """``fallos``: each source that could not be read, and why."""
    return Vista(FUENTES, tuple(
        Condicion(
            f"{FUENTES}:{name}", "critica",
            f"{QUE[name]}\nDetalle: {textos.limpio(why)}\n{textos.DILO}",
            f"Ya se puede otra vez. Lo que pasaba: {QUE[name]}", SIN_LEER,
        )
        for name, why in sorted(fallos.items())
    ))  # fmt: skip


__all__ = ["ATRAS", "BASE", "DISCO", "DISCOS", "RESUMEN", "SYSTEMD", "Alerta", "Disco", "Lectura",
           "Systemd", "Unidad", "abre", "como_esta", "lee_alertas", "lee_bloqueos", "lee_discos",
           "lee_systemd", "memoria_libre", "unidades_de", "ve_base", "ve_discos", "ve_fuentes",
           "ve_resumen", "ve_systemd"]  # fmt: skip
