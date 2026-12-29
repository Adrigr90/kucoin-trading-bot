"""The daily capture of Kraken's fees (02 §7.12.6): when and how, as KuCoin's.

Two public answers have them: the tables of fees and the contracts. Both go once, in the budget of
the recorder, which is of 5 requests a second."""

from __future__ import annotations

from typing import Final

from kbot.capa.captura import KRAKEN_CONTRACTS, KRAKEN_FEES
from kbot.core.clock import Clock
from kbot.ingest.comisiones import Capturas, Recibida, Registro
from kbot.kraken.rest import Rest

RESPUESTAS: Final = ((KRAKEN_FEES, "feeschedules"), (KRAKEN_CONTRACTS, "instruments"))


class ComisionesKraken(Capturas):
    mercados = ("FUTURES",)

    def __init__(self, rest: Rest, registro: Registro, clock: Clock) -> None:
        super().__init__(registro, clock)
        self._rest = rest

    async def recoger(self) -> list[Recibida]:
        out = []
        for archivo, ruta in RESPUESTAS:
            answer = await self._rest.pide(ruta, intentos=1)
            out.append(Recibida(archivo, answer.url, answer.recibida, answer.texto.encode()))
        return out


__all__ = ["RESPUESTAS", "ComisionesKraken"]
