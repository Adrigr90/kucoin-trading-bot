"""The clock of a service and what it says to systemd (``02`` §7.7.2 and §7.8.4)."""

from __future__ import annotations

import os
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final, Protocol

AVISO_S: Final = 5.0  # between two messages of being alive
VIVO: Final = "WATCHDOG=1"
LISTO: Final = "READY=1"


class Reloj(Protocol):
    def ahora(self) -> datetime:
        """The instant of the machine, in UTC."""

    def tic(self) -> float:
        """Seconds that never go back."""

    def dormir(self, segundos: float) -> None:
        """Less, if the service is told to stop."""

    def parado(self) -> bool:
        """Whether it was told to stop."""


@dataclass(frozen=True)
class RelojReal:
    parada: threading.Event = field(default_factory=threading.Event)

    def ahora(self) -> datetime:
        return datetime.now(UTC)

    def tic(self) -> float:
        return time.monotonic()

    def dormir(self, segundos: float) -> None:
        if segundos > 0:
            self.parada.wait(segundos)

    def parado(self) -> bool:
        return self.parada.is_set()


@dataclass
class Systemd:
    """The messages to systemd (``sd_notify``), if it started the process. That it is alive is
    said at each thing done, and sent once in a while."""

    reloj: Reloj
    a: str | None = field(default_factory=lambda: os.environ.get("NOTIFY_SOCKET"))
    ultimo: float = float("-inf")

    def __call__(self, texto: str) -> None:
        now = self.reloj.tic()
        if not self.a or (texto == VIVO and now - self.ultimo < AVISO_S):
            return
        address = "\0" + self.a[1:] if self.a.startswith("@") else self.a
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
            channel.sendto(texto.encode(), address)
        self.ultimo = now
