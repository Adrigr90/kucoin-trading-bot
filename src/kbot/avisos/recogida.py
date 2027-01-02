"""One look at everything (``02`` §13.3): what has to be told is left in the mailbox, in words.

**First it is saved, and then it is told.** What was seen and the notices that it gives go to the
state in one write; then each notice goes to the mailbox. A cut in between leaves the rest to the
next pass, which begins with them: the same notices, with the same names.

**Each source has its time.** One that hangs is one that does not answer, and the pass, which has
50 s, goes on with the others."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Final

import psycopg
import structlog

from kbot.avisos import fuentes, textos
from kbot.avisos.buzon import CARPETAS, ENVIADOS, LATIDO, PENDIENTES, Aviso, Buzon
from kbot.avisos.fuentes import ATRAS, BASE, DISCO, RESUMEN, SYSTEMD, Disco, Lectura, Systemd
from kbot.avisos.plazo import en_plazo
from kbot.avisos.temas import Estado, EstadoIlegible, Vista, cuenta, escrito, leido
from kbot.core.clock import to_rfc3339
from kbot.upload.durable import read_json, write_json

log = structlog.get_logger("kbot.avisos")

ESTADO: Final = "estado.json"
DIA: Final = timedelta(days=1)
PLAZO_S: Final = 10.0  # for the reading of each of the four sources
PARTE: Final = time(6)  # UTC; the summary of the simulated is made at 00:20
# Every hour it looks at how old the last copy is that was verified in the cloud (``02`` §7.11.5).
COPIA: Final = "kbot-vigila-kraken.service"
COPIA_MIRADA: Final = timedelta(hours=2)  # since when that is not known, if it does not look again


@dataclass(frozen=True, slots=True)
class Ojos:
    """What looks at each thing. The base and the summary, only if there is an account."""

    systemd: Callable[[], Systemd] = fuentes.lee_systemd
    discos: Callable[[], dict[str, Disco]] = fuentes.lee_discos
    memoria: Callable[[], int | None] = fuentes.memoria_libre
    conectar: Callable[[], psycopg.Connection] | None = None
    cuenta: int = 0
    resumenes: Path | None = None


@dataclass(slots=True)
class Recogida:
    """One pass. It is made again for each one: nothing of it lasts but what is in its folder."""

    buzon: Buzon
    carpeta: Path  # of its state
    ojos: Ojos
    estado: Estado = field(default_factory=Estado)
    fallos: dict[str, str] = field(default_factory=dict)
    systemd: Systemd | None = None
    discos: Mapping[str, Disco] = field(default_factory=dict)
    resumen: str | None = None

    def pasada(self, ahora: datetime) -> int:
        """Looks once. How many notices are new; what could not be read is in ``fallos``."""
        self._recuerda(ahora)
        self.buzon.deja(self.estado.salida)  # what a cut left
        vistas = self._mira(ahora)
        self.estado.salida = [
            *cuenta(self.estado, vistas, ahora, lambda at: textos.hora(at, ahora)),
            *self._del_dia(ahora),
        ]
        self._guarda()
        new = self.buzon.deja(self.estado.salida)
        if self.estado.salida:
            self.estado.salida = []
            self._guarda()
        write_json(self.buzon.raiz / LATIDO, {"at": to_rfc3339(ahora)}, self.buzon.ops)
        return new

    def _recuerda(self, ahora: datetime) -> None:
        """Without a state, it is the first time, or the state is lost: then something had been
        told, and the alerts are read from a day back (``desde``)."""
        try:
            self.estado, lost = leido(read_json(self.carpeta / ESTADO)), False
        except FileNotFoundError:
            self.estado, lost = Estado(), any(self.buzon.nombres(f) for f in CARPETAS)
        except (EstadoIlegible, ValueError) as error:
            log.error("estado_ilegible", error=str(error)[:200])
            self.estado, lost = Estado(), True
        if self.ojos.conectar is not None:
            since = {"desde": to_rfc3339(ahora - ATRAS if lost else ahora)}
            self.estado.memoria.setdefault(BASE, since)

    def _guarda(self) -> None:
        write_json(self.carpeta / ESTADO, escrito(self.estado), self.buzon.ops)

    # -- what each source says ---------------------------------------------------------------------

    def _mira(self, ahora: datetime) -> list[Vista]:
        """Each source apart: one that fails leaves the others, and what was known of it."""
        sources: dict[str, Callable[[datetime], Vista]] = {
            SYSTEMD: self._systemd,
            DISCO: self._discos,
        }
        if self.ojos.conectar is not None:
            sources[BASE] = self._base
        if self.ojos.resumenes is not None and _hora_utc(ahora) >= PARTE:
            sources[RESUMEN] = self._resumen
        out = []
        for name, look in sources.items():
            try:
                out.append(look(ahora))
            except Exception as error:  # whatever it is, the others are looked at
                self.fallos[name] = f"{type(error).__name__}: {error}"
                log.error("fuente", fuente=name, error=self.fallos[name][:500])
        return [*out, fuentes.ve_fuentes(self.fallos)]

    def _systemd(self, ahora: datetime) -> Vista:
        self.systemd = en_plazo(PLAZO_S, self.ojos.systemd)
        return fuentes.ve_systemd(self.systemd, self.estado.memoria.setdefault(SYSTEMD, {}), ahora)

    def _discos(self, ahora: datetime) -> Vista:
        self.discos = en_plazo(PLAZO_S, self.ojos.discos)
        bad = {key for key, tema in self.estado.temas.items() if tema.mal}
        return fuentes.ve_discos(self.discos, bad)

    def _base(self, ahora: datetime) -> Vista:
        """With the mailbox full the alerts are not read: they wait in the base (F7E1-04)."""
        memory, full = self.estado.memoria[BASE], self.buzon.lleno()

        def look() -> tuple[Lectura | None, tuple[str, ...]]:
            assert self.ojos.conectar is not None  # noqa: S101 - it is asked only if there is one
            with closing(fuentes.abre(self.ojos.conectar)) as conn:
                blocks = fuentes.lee_bloqueos(conn, self.ojos.cuenta)
                return None if full else fuentes.lee_alertas(conn, memory, ahora), blocks

        read, blocks = en_plazo(PLAZO_S, look)
        if full:
            log.warning("buzon_lleno", pendientes=len(self.buzon.nombres(PENDIENTES)))
        return fuentes.ve_base(read, blocks, memory)

    def _resumen(self, ahora: datetime) -> Vista:
        folder, yesterday = self.ojos.resumenes, ahora.astimezone(UTC).date() - DIA
        assert folder is not None  # noqa: S101 - it is asked only if there is one
        seen, self.resumen = en_plazo(PLAZO_S, lambda: fuentes.ve_resumen(folder, yesterday))
        return seen

    # -- once a day --------------------------------------------------------------------------------

    def _del_dia(self, ahora: datetime) -> list[Aviso]:
        """The report of the day, from 06:00 UTC on, and what the simulated did yesterday, then or
        as soon as it is there."""
        if _hora_utc(ahora) < PARTE:
            return []
        today = ahora.astimezone(UTC).date()
        at, out = datetime.combine(today, PARTE, UTC), []
        if self._toca_hoy("parte", today):
            out.append(Aviso(f"parte:{today}", "informativa", at, textos.cabe(self._parte(ahora))))
        if self.resumen is not None and self._toca_hoy("resumen", today):
            said = f"🔵 El simulado, ayer\n\n{textos.sin_enlaces(self.resumen).strip()}"
            after = at + timedelta(seconds=1)
            out.append(Aviso(f"resumen:{today}", "informativa", after, textos.cabe(said)))
        return out

    def _toca_hoy(self, what: str, today: date) -> bool:
        """Once a day; asking is taking it as told."""
        told = self.estado.memoria.get(what) == today.isoformat()
        self.estado.memoria[what] = today.isoformat()
        return not told

    def _parte(self, ahora: datetime) -> str:
        here = ahora.astimezone(textos.ESPANA)
        lines = [f"🔵 Parte del {here.day} {textos.MESES[here.month - 1]}", ""]
        if self.systemd is None:
            lines.append("Piezas del bot: no se ha podido mirar.")
        else:
            lines.append(f"Piezas vigiladas en el servidor: {len(self.systemd.vigiladas)}.")
        wrong = [
            t.texto.partition("\n")[0] for t in self.estado.temas.values() if t.mal and t.dicho
        ]
        lines.append(f"Cosas que están mal: {len(wrong) or 'ninguna'}.")
        lines += [f"  · {what}" for what in wrong]
        since = f"{(ahora - DIA).astimezone(UTC):%Y%m%dT%H%M%S%f}Z"
        sent = sum(name >= since for name in self.buzon.nombres(ENVIADOS))
        lines.append(f"Avisos del último día ya enviados: {sent}.")
        waiting = len(self.buzon.nombres(PENDIENTES))
        if waiting:
            lines.append(f"Avisos sin salir todavía: {waiting}.")
        lines.append(f"Copia de Kraken en la nube: {self._copia(ahora)}.")
        for path, disk in sorted(self.discos.items()):
            lines.append(f"Sitio en {fuentes.DISCOS.get(path, path)}: {textos.gigas(disk.libre)}.")
        free = self.ojos.memoria()
        if free is not None:
            lines.append(f"Memoria libre: {textos.gigas(free)}.")
        return "\n".join(
            [*lines, "", "Si un día no te llega este parte antes de las 9, díselo a Claude."]
        )

    def _copia(self, ahora: datetime) -> str:
        """What the check of the copies says, and never that an upload ended well, which may have
        sent nothing (F7E1-07)."""
        units = () if self.systemd is None else self.systemd.unidades
        looked = next((u.acabo_bien for u in units if u.nombre == COPIA), None)
        if looked is None or ahora - looked > COPIA_MIRADA:
            return "no se ha podido comprobar que esté al día"
        return f"al día a las {textos.hora(looked, ahora)}"


def _hora_utc(at: datetime) -> time:
    return at.astimezone(UTC).time()


__all__ = ["Ojos", "Recogida"]
