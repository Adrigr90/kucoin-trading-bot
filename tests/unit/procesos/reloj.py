"""A clock of the tests: it only goes on when something takes its time, or somebody waits."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

T0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


@dataclass
class RelojFalso:
    t: float = 0.0
    fin: float = float("inf")  # when the service is told to stop
    pared: float = 0.0  # how much the clock of the machine was corrected
    esperas: list[tuple[float, float]] = field(default_factory=list)

    def ahora(self) -> datetime:
        return T0 + timedelta(seconds=self.t + self.pared)

    def tic(self) -> float:
        return self.t

    def dormir(self, segundos: float) -> None:
        self.esperas.append((self.t, segundos))
        self.t += max(segundos, 0.0)

    def parado(self) -> bool:
        return self.t >= self.fin


def nada(_: str) -> None:
    """No systemd."""
