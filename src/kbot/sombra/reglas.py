"""The numbers and the dates of the portfolio that is followed (``config/sombra/cartera66.json``,
``02`` §12.9). What is arithmetic of the signals is in ``senales``."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

RAIZ: Final = Path(__file__).resolve().parents[3]
RUTA: Final = RAIZ / "config" / "sombra" / "cartera66.json"


def _valor(nombre: str, dicho: Any) -> Any:
    if isinstance(dicho, Mapping):
        return SimpleNamespace(**{k: _valor(k, v) for k, v in dicho.items()})
    if nombre in {"revisiones", "ultimo_cierre", "sin_parejas_desde"}:
        return (
            tuple(map(date.fromisoformat, dicho))
            if isinstance(dicho, list)
            else date.fromisoformat(dicho)
        )
    if nombre in {"clases", "fuera"}:
        return frozenset(dicho)
    if isinstance(dicho, list):
        return tuple(_valor("", x) for x in dicho)
    return Decimal(dicho) if isinstance(dicho, str) else dicho


CARTERA: Final = _valor("", json.loads(RUTA.read_text(encoding="utf-8")))


def se_puede_abrir(contrato: Mapping[str, Any]) -> bool:
    """A perpetual of the portfolio, for a European client and trading (§12.9.2)."""
    return es_de_la_cartera(contrato) and es_europeo(contrato) and se_negocia(contrato)


def es_de_la_cartera(contrato: Mapping[str, Any]) -> bool:
    return (
        str(contrato.get("symbol")).startswith("PF_")
        and contrato.get("category") in CARTERA.contratos.clases
        and contrato.get("symbol") not in CARTERA.contratos.fuera
    )


def es_europeo(contrato: Mapping[str, Any]) -> bool:
    permitido = contrato.get("platformsPermitted")
    return isinstance(permitido, list) and "europa" in permitido


def se_negocia(contrato: Mapping[str, Any]) -> bool:
    return contrato.get("tradeable") is True and not (
        contrato.get("suspended") or contrato.get("postOnly")
    )
