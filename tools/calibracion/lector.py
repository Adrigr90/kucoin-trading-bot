"""The single reader of market minutes of the calibration (``02`` §6.11.2, F4-AL-02).

Every minute the tool reads, from either source and also inside the backtest engine of
``T_max``, goes through ``Lector.leer``. A minute outside its authorised window stops the tool
with ``FueraDeVentana``: it is never skipped in silence, and nothing is written. The reader
keeps, per source and instrument, how many minutes it read and the first and last one, for the
record of the calibration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

MINUTE: Final = timedelta(minutes=1)

#: The cut C (§6.11.2): fixed before reading anything.
CORTE: Final = datetime(2026, 12, 20, tzinfo=UTC)


def _minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


@dataclass(frozen=True)
class Ventana:
    """Minutes ``[inicio, fin)`` of one source."""

    inicio: datetime
    fin: datetime

    def __post_init__(self) -> None:
        for moment in (self.inicio, self.fin):
            if moment.utcoffset() != timedelta(0) or moment != _minute(moment):
                raise ValueError(f"not a UTC minute: {moment!r}")
        if self.inicio >= self.fin:
            raise ValueError("empty window")

    def contiene(self, minuto: datetime) -> bool:
        return self.inicio <= minuto < self.fin


#: The two authorised windows (§6.11.2): the development of F3 and the recorder up to C.
VENTANAS: Final = {
    "desarrollo": Ventana(datetime(2024, 11, 19, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)),
    "grabador": Ventana(datetime(2026, 11, 19, 22, 10, tzinfo=UTC), CORTE),
}


class FueraDeVentana(Exception):
    """A minute outside its authorised window reached the reader: the tool stops."""


@dataclass
class _Cuenta:
    minutos: int
    primero: datetime
    ultimo: datetime


class Lector:
    """Checks and counts every minute read, per source and instrument."""

    def __init__(self, ventanas: dict[str, Ventana] | None = None) -> None:
        self._ventanas = dict(VENTANAS if ventanas is None else ventanas)
        self._cuentas: dict[tuple[str, str], _Cuenta] = {}

    def leer(self, fuente: str, instrumento: str, minuto: datetime) -> datetime:
        """``minuto`` itself if it is a UTC minute of the window of ``fuente``; else stop."""
        ventana = self._ventanas.get(fuente)
        if ventana is None:
            raise FueraDeVentana(f"fuente sin ventana autorizada: {fuente!r}")
        if minuto.tzinfo is None or minuto.utcoffset() != timedelta(0) or minuto != _minute(minuto):
            raise FueraDeVentana(f"{fuente} {instrumento}: no es un minuto UTC: {minuto!r}")
        if not ventana.contiene(minuto):
            raise FueraDeVentana(
                f"{fuente} {instrumento}: {minuto.isoformat()} fuera de"
                f" [{ventana.inicio.isoformat()}, {ventana.fin.isoformat()})"
            )
        cuenta = self._cuentas.get((fuente, instrumento))
        if cuenta is None:
            self._cuentas[(fuente, instrumento)] = _Cuenta(1, minuto, minuto)
        else:
            cuenta.minutos += 1
            cuenta.primero = min(cuenta.primero, minuto)
            cuenta.ultimo = max(cuenta.ultimo, minuto)
        return minuto

    def registro(self) -> dict[str, dict[str, dict[str, object]]]:
        """The counts for the record: per source and instrument, sorted by name."""
        out: dict[str, dict[str, dict[str, object]]] = {}
        for (fuente, instrumento), cuenta in sorted(self._cuentas.items()):
            out.setdefault(fuente, {})[instrumento] = {
                "minutos": cuenta.minutos,
                "primero": cuenta.primero.isoformat(),
                "ultimo": cuenta.ultimo.isoformat(),
            }
        return out
