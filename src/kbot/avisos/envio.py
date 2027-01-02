"""Sends what waits in the mailbox (``02`` §13.3.5). It has the network, and does not see the base.

**A notice has been given when Telegram has taken a message that had it whole.** Only then is it
moved, and only those that the message had. A cut in between, or an answer that is lost, sends it
again: at least once, never none."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final

import structlog

from kbot.avisos import textos
from kbot.avisos.buzon import (
    ENVIADOS,
    LATIDO,
    PENDIENTES,
    RECHAZADOS,
    Aviso,
    AvisoIlegible,
    Buzon,
    Nivel,
)  # fmt: skip
from kbot.avisos.telegram import Telegram
from kbot.core.clock import from_rfc3339, to_rfc3339
from kbot.upload.durable import PersistenceError, read_json, write_json

log = structlog.get_logger("kbot.telegram")

MEMORIA: Final = "envio.json"
POR_PASADA: Final = 10  # requests
HASTA_S: Final = 35.0  # of the pass: from there on, none begins
SUELTOS: Final = 10  # with more than these waiting, each message takes several
MENSAJE: Final = 4096  # characters, as Telegram counts them
ENTRE: Final = "\n\n" + "—" * 8 + "\n\n"
ATRASO: Final = timedelta(minutes=10)  # of the one that looks
CADA: Final = timedelta(hours=6)  # that it is told again


class Para(Exception):
    """Nothing more in this pass. ``bien``: the next one goes on, and nobody has to do anything."""

    def __init__(self, por_que: str, bien: bool) -> None:
        super().__init__(por_que)
        self.bien = bien


def largo(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@dataclass(slots=True)
class Envio:
    """One pass."""

    buzon: Buzon
    telegram: Telegram
    chat: int
    carpeta: Path  # of what it remembers, in /run
    espera: datetime | None = None  # until when nothing is asked
    atraso: datetime | None = None  # when it was last told that nobody looks
    dados: int = 0
    _empieza: float = field(default=0.0)

    def pasada(self, ahora: datetime) -> bool:
        """Sends what it can. False: somebody has to look at it."""
        self._recuerda()
        self._empieza = self.telegram.reloj()
        if self.espera is not None and ahora < self.espera:
            log.info("espera", hasta=to_rfc3339(self.espera))
            return True
        well = True
        try:
            self._mira_la_recogida(ahora)
            self._vacia(ahora)
        except Para as stop:
            well = stop.bien
            (log.warning if well else log.error)("para", por_que=str(stop))
        self.buzon.limpia(ahora)
        log.info("pasada", dados=self.dados, peticiones=self.telegram.hechas)
        return well

    # -- what waits --------------------------------------------------------------------------------

    def _vacia(self, ahora: datetime) -> None:
        names = self.buzon.nombres(PENDIENTES)
        several = len(names) > SUELTOS
        while names:
            batch = self._tanda(names, several)
            names = names[len(batch) :]
            if len(batch) > 1 and self._manda([a for _, a in batch if a is not None], ahora):
                self._pasa([name for name, _ in batch], ENVIADOS)
                continue
            for name, notice in batch:  # one alone, or one of them is not valid
                self._uno(name, notice, ahora)

    def _tanda(self, names: Sequence[str], several: bool) -> list[tuple[str, Aviso | None]]:
        """The first ones, whole, that fit in a message, in their order. None is one that cannot
        be read, which goes by itself."""
        batch: list[tuple[str, Aviso | None]] = []
        size = 0
        for name in names:
            try:
                notice: Aviso | None = self.buzon.lee(name)
            except AvisoIlegible as error:
                log.error("aviso_ilegible", nombre=name, error=str(error))
                notice = None
            size += largo(ENTRE) * bool(batch) + (
                MENSAJE if notice is None else largo(notice.texto)
            )
            if batch and size > MENSAJE:
                break
            batch.append((name, notice))
            if notice is None or not several:
                break
        return batch

    def _uno(self, name: str, notice: Aviso | None, ahora: datetime) -> None:
        fits = notice is not None and largo(notice.texto) <= MENSAJE
        if notice is not None and fits and self._manda([notice], ahora):
            self._pasa([name], ENVIADOS)
            return
        level: Nivel = "aviso" if notice is None else notice.nivel
        said = (
            "🟡 Hay un aviso que no se ha podido enviar tal como es."
            f"\nNúmero: {name.removesuffix('.json')}.\n{textos.DILO}"
        )
        self._di(said, level, ahora)
        self._pasa([name], RECHAZADOS)

    def _pasa(self, names: Sequence[str], folder: str) -> None:
        self.buzon.pasa(names, folder)
        self.dados += len(names)

    # -- a message ---------------------------------------------------------------------------------

    def _di(self, text: str, nivel: Nivel, ahora: datetime) -> None:
        """One that is written here. If that is not valid either, it is not because of the text."""
        if not self._manda([Aviso("fijo", nivel, ahora, text)], ahora):
            raise Para("Telegram no acepta ni un texto fijo: mirar el chat", bien=False)

    def _manda(self, notices: Sequence[Aviso], ahora: datetime) -> bool:
        """Whether Telegram has taken it; not, that it says that it is not valid. Anything else
        ends the pass."""
        if self.telegram.hechas >= POR_PASADA:
            raise Para("queda para la pasada siguiente", bien=True)
        self.telegram.turno()
        if self.telegram.reloj() - self._empieza >= HASTA_S:
            raise Para("queda para la pasada siguiente: se acaba el tiempo", bien=True)
        said = self.telegram.pide(
            "sendMessage",
            chat_id=self.chat,
            text=ENTRE.join(notice.texto for notice in notices),
            disable_notification=all(notice.nivel != "critica" for notice in notices),
            link_preview_options={"is_disabled": True},
        )
        if said.aceptado:
            return True
        if said.codigo == 400:
            return False
        if said.espera is not None:
            lasted = timedelta(seconds=self.telegram.reloj() - self._empieza)
            self.espera = ahora + lasted + timedelta(seconds=said.espera)
            self._guarda()
            raise Para(f"Telegram pide esperar {said.espera} s", bien=True)
        if said.nada:
            raise Para(f"Telegram no contesta ({said.codigo or said.motivo})", bien=True)
        raise Para(f"Telegram no lo admite ({said.codigo}): mirar la clave o el chat", bien=False)

    # -- the one that looks ------------------------------------------------------------------------

    def _mira_la_recogida(self, ahora: datetime) -> None:
        """Its mark says when it last ended well. Nobody else would tell that it does not."""
        try:
            last = from_rfc3339(read_json(self.buzon.raiz / LATIDO)["at"])
        except (OSError, ValueError, KeyError, TypeError):
            last = None
        if last is not None and ahora - last <= ATRASO:
            if self.atraso is not None:
                self._di("🟢 Ya se vuelve a mirar cómo está el bot.", "informativa", ahora)
                self.atraso = None
                self._guarda()
            return
        if self.atraso is not None and ahora - self.atraso < CADA:
            return
        since = "" if last is None else f" desde las {textos.hora(last, ahora)}"
        self._di(
            f"🔴 Nadie mira cómo está el bot{since}. Mientras siga así no te llegará ningún otro"
            f" aviso nuevo.\n{textos.DILO}",
            "critica", ahora,
        )  # fmt: skip
        self.atraso = ahora
        self._guarda()

    # -- what it remembers -------------------------------------------------------------------------

    def _recuerda(self) -> None:
        """What is not there, or cannot be read, costs a request or a message more."""
        try:
            said = read_json(self.carpeta / MEMORIA)
            self.espera, self.atraso = _instante(said["espera"]), _instante(said["atraso"])
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as error:
            log.error("memoria_ilegible", error=type(error).__name__)

    def _guarda(self) -> None:
        said = {
            "espera": None if self.espera is None else to_rfc3339(self.espera),
            "atraso": None if self.atraso is None else to_rfc3339(self.atraso),
        }
        try:
            write_json(self.carpeta / MEMORIA, said, self.buzon.ops)
        except PersistenceError as error:
            log.error("memoria_sin_guardar", error=type(error).__name__)


def _instante(said: Any) -> datetime | None:
    return None if said is None else from_rfc3339(said)


__all__ = ["ATRASO", "CADA", "HASTA_S", "MENSAJE", "POR_PASADA", "SUELTOS", "Envio", "largo"]
