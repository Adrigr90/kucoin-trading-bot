"""The words of the notices (``02`` §13.3.4): what happens, and what the owner has to do.

Whatever is not in a table comes out with the name it has in the code. Nothing is left out because
nobody gave it words."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo

from kbot.avisos.buzon import NIVELES, Nivel

ESPANA: Final = ZoneInfo("Europe/Madrid")
MESES: Final = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
LARGO: Final = 300  # of what comes from an error
CABE: Final = 3500  # of a whole notice, in a message that takes 4,096
SIGUE: Final = "\n… (sigue en el servidor)"
DILO: Final = "Qué hacer: díselo a Claude."
NADA: Final = "Qué hacer: nada."
ESPERA: Final = "Qué hacer: nada por ahora. Si sigue mañana, díselo a Claude."

UNIDADES: Final[Mapping[str, str]] = {
    "svc-ingest": "el grabador de precios",
    "svc-risk": "el control de riesgo",
    "svc-broker": "el simulador de órdenes",
    "svc-watchdog": "el vigilante",
    "svc-strategy": "las estrategias",
    "kbot-alerta": "el apunte de que una pieza ha fallado",
    "kbot-archive-daily": "el archivado diario de los datos",
    "kbot-archive-elegibilidad": "la comprobación de los días archivados",
    "kbot-archive-externo": "la comprobación del disco externo",
    "kbot-archive-prepare": "la preparación de los días siguientes en la base",
    "kbot-avisos": "la recogida de avisos",
    "kbot-backup": "la copia de seguridad",
    "kbot-backup-globals": "la copia semanal de usuarios y permisos",
    "kbot-backup-previa": "la copia de antes de una actualización",
    "kbot-consumo": "la medida de consumo del servidor",
    "kbot-contraste": "la comparación con lo que cobraría Kraken",
    "kbot-contraste-tasas": "las tasas de la comparación con Kraken",
    "kbot-ensayo": "el ensayo mensual de restaurar una copia",
    "kbot-ensayo-copia": "la copia para el ensayo de restaurar",
    "kbot-estadisticas": "las estadísticas de la base",
    "kbot-guardcheck": "la prueba de la protección de los datos del servidor",
    "kbot-metadata-guard": "la protección de los datos del servidor",
    "kbot-metricas": "las métricas de Oracle",
    "kbot-netcheck": "la prueba de que un programa no tiene red",
    "kbot-restaurar": "la restauración de copias",
    "kbot-restaurar-ejecutar": "la restauración de una copia",
    "kbot-restaurar-limpieza": "la limpieza después de restaurar",
    "kbot-resumen": "el resumen diario",
    "kbot-retirar": "la retirada de los días antiguos",
    "kbot-sombra": "la captura de las ofertas de Kraken",
    "kbot-sombra-baja": "la bajada única de la historia para la cartera que se sigue",
    "kbot-sombra-decide": "lo que decide cada día la cartera que se sigue",
    "kbot-sombra-diaria": "la captura diaria de las ofertas de Kraken",
    "kbot-sombra-horaria": "la captura de cada hora de las ofertas de Kraken",
    "kbot-telegram": "el envío de los avisos",
    "kbot-titulares": "el grabador de noticias",
    "kbot-upload": "la subida de las copias a la nube",
    "kbot-vigila": "la comprobación del almacén de copias",
}
# The units that each installation has for itself.
DE_CADA_UNA: Final = frozenset({
    "svc-ingest", "svc-risk", "svc-broker", "svc-watchdog", "svc-strategy", "kbot-alerta",
    "kbot-archive-daily", "kbot-netcheck",
    "kbot-archive-prepare", "kbot-backup", "kbot-backup-globals", "kbot-ensayo",
    "kbot-ensayo-copia", "kbot-estadisticas", "kbot-restaurar-ejecutar", "kbot-resumen",
    "kbot-upload",
})  # fmt: skip
EXTERNO: Final = "srv-kbot-sftp-"  # what the disk at the owner's home reads
RELOJES: Final[Mapping[str, str]] = {"timer": "el reloj que lanza ", "path": "lo que espera a "}

# Each block of the account (§6.10): its level, how many minutes it has to last, and its words.
BLOQUEOS: Final[Mapping[str, tuple[Nivel, int, str, str]]] = {
    "halt_dd": (
        "critica", 0, "El bot ya no abre operaciones: ha perdido demasiado desde su máximo.",
        "Qué hacer: revisarlo con Claude. No vuelve a abrir hasta que tú lo decidas.",
    ),
    "parada_general": (
        "critica", 0, "Parada general del bot: las cuentas no cuadran, o falta dinero.", DILO,
    ),
    "limite_diario": (
        "critica", 0, "El bot no abre más operaciones hoy: ha llegado a la pérdida máxima del día.",
        "Qué hacer: nada. Mañana vuelve solo.",
    ),
    "estado_no_fiable": ("critica", 0, "El bot no se fía de sus propias cuentas y no abre.", DILO),
    "limites_alterados": (
        "critica", 0, "Los límites de riesgo no son los que están aprobados. El bot no abre.", DILO,
    ),
    "stops_sin_supervisar": (
        "critica", 2, "Nadie está mirando si hay que cerrar las operaciones abiertas.", DILO,
    ),
    "sin_watchdog": ("critica", 2, "El vigilante no da señales de vida.", DILO),
    "equity_no_determinable": (
        "critica", 2, "No se puede calcular cuánto vale la cuenta: faltan precios.", DILO,
    ),
    "equity_invalida": ("critica", 2, "El valor de la cuenta que sale no es posible.", DILO),
    "foto_invalida": (
        "aviso", 15, "Los datos de la cuenta no cuadran entre sí, y el bot no abre.", DILO,
    ),
    "arranque": ("aviso", 15, "El bot ha arrancado y todavía no da la cuenta por buena.", DILO),
    "no_reconciliado": ("aviso", 15, "Falta por comprobar parte de la cuenta.", DILO),
    "cuenta_a_medias": ("aviso", 15, "La cuenta lleva rato a medio poner al día.", DILO),
    "e0_pendiente": ("aviso", 15, "El día ha empezado y falta fijar con cuánto dinero.", DILO),
    "estimacion_incompleta": ("aviso", 15, "Faltan datos para medir bien el riesgo.", DILO),
}  # fmt: skip

# Each reason of an alert (§7.7.6): its words, and what to do.
MOTIVOS: Final[Mapping[str, tuple[str, str]]] = {
    "servicio_parado": ("Una pieza del bot no da señales.", DILO),
    "sin_comisiones": ("Hace más de un día que no se leen las comisiones de Kraken.", DILO),
    "puente_sin_evaluar": ("Las señales de las estrategias llevan rato sin mirarse.", DILO),
    "orden_sin_asentar": ("Una orden del simulado no acaba de quedar apuntada.", ESPERA),
    "supuesto_desmentido": ("Un dato que llegó tarde cambia algo que se dio por bueno.", ESPERA),
    "cruce_tardio": (
        "El precio llegó al stop y se vio tarde. Durante ese rato la operación no tuvo protección.",
        DILO,
    ),
    "recorrido_exceso": ("Una salida tardó más de lo que puede tardar.", DILO),
    "recorrido_indeterminado": ("No se sabe cuánto tardó una salida.", ESPERA),
    "resultado_objetado": ("Un dato posterior discute el resultado de una operación.", ESPERA),
    "negociable": ("Se dio por resto una cantidad que todavía se puede vender.", ESPERA),
    "actuacion_pendiente": ("El control de riesgo espera a que se aclare una parada.", DILO),
    "conjunto_irrecuperable": ("Los parámetros de riesgo no se pueden leer.", DILO),
    "sin_conjunto": ("No hay parámetros de riesgo aprobados para usar.", DILO),
}


def nombre(unidad: str) -> str:
    """What a unit is, in words: ``kbot-backup-kraken.timer``, the clock of Kraken's copy."""
    base, _, clase = unidad.rpartition(".")
    base = base.partition("@")[0] if not base.startswith("postgresql@") else base
    if base.startswith("postgresql@"):
        return "la base de datos de Kraken" if base.endswith("-kraken") else "la base de KuCoin"
    if unidad == "srv-kbot.mount":
        return "el disco de los datos"
    if clase == "mount" and base.startswith(EXTERNO):
        return f"la carpeta «{limpio(base.removeprefix(EXTERNO), 40)}» del disco externo"
    corta = base.removesuffix("-kraken")
    if corta not in UNIDADES:
        return f"«{limpio(unidad, 80)}»"
    whose = ""
    if corta in DE_CADA_UNA:
        whose = " de Kraken" if base != corta else " de KuCoin"
    return f"{RELOJES.get(clase, '')}{UNIDADES[corta]}{whose}"


def hora(at: datetime, ahora: datetime) -> str:
    """Of Spain: the hour, and the day if it is not today."""
    here, now = at.astimezone(ESPANA), ahora.astimezone(ESPANA)
    day = "" if here.date() == now.date() else f" del {here.day} {MESES[here.month - 1]}"
    year = "" if here.year == now.year else f" {here.year}"
    return f"{here:%H:%M}{day}{year} (hora de España)"


def gigas(n: float) -> str:
    return f"{n / 1024**3:.1f} GB".replace(".", ",")


def sin_enlaces(text: str) -> str:
    """Without controls, except the ends of line, and without what Telegram turns into a link: an
    address, ``kraken.com``, ``main.py``, ``10.0.0.1``, ``@name``, ``#word``, ``/order``. The
    numbers stay as they are: they have one point at most."""
    text = "".join(" " if unicodedata.category(c)[0] in "CZ" and c != "\n" else c for c in text)
    text = re.sub(r"\w[\w+.-]*://\S*", "(dirección)", text)
    text = re.sub(r"\d+(?:\.\d+){2,}", lambda m: m[0].replace(".", " "), text)
    return re.sub(r"(?<=\S)\.(?=[^\s\d])|(?<=[^\s\d])\.(?=\S)|[@#/\\\\]", " ", text)


def limpio(said: object, largo: int = LARGO) -> str:
    """What is not written here, in a line no longer than ``largo``, and without links."""
    text = re.sub(r"\s+", " ", sin_enlaces(str(said))).strip()
    return text if len(text) <= largo else text[: largo - 1] + "…"


def cabe(text: str, largo: int = CABE) -> str:
    """The text, cut to what fits in a message, which says so. Counted as Telegram does: one of
    the characters outside the basic plane is two."""
    data = text.encode("utf-16-le")
    if len(data) <= 2 * largo:
        return text
    cut = data[: 2 * (largo - len(SIGUE))].decode("utf-16-le", errors="ignore")
    return cut + SIGUE


def tipo_de(clave: str, dicho: Mapping[str, Any]) -> str:
    """The kind of an alert, by what it says of itself."""
    if "actuacion" in dicho:
        return f"actuacion:{dicho.get('estado')}"
    for field in ("motivo", "parada"):
        if dicho.get(field):
            return str(dicho[field])
    if dicho.get("que"):
        return f"averia:{str(dicho['que']).partition(':')[0]}"
    if "evento" in dicho:
        return "evento_fallido"
    if "motivos" in dicho:
        return "motivos"
    if ":alerta_liquidacion:" in clave:
        return "liquidacion:incumple" if ":incumple:" in clave else "liquidacion:cumple"
    return clave.partition(":")[0]


def nivel_de(tipo: str, dicho: Mapping[str, Any]) -> Nivel:
    """The one it brings. Of those that bring none, a position too near its liquidation matters
    most."""
    given = dicho.get("gravedad")
    if given in NIVELES:
        return given  # type: ignore[no-any-return]
    return "critica" if tipo == "liquidacion:incumple" else "aviso"


def alerta(clave: str, dicho: Mapping[str, Any], simbolo: str | None) -> tuple[str, str]:
    """The kind of an alert, and its words."""
    tipo = tipo_de(clave, dicho)
    if tipo in MOTIVOS:
        que, hacer = MOTIVOS[tipo]
        if tipo == "servicio_parado" and dicho.get("servicio"):
            que = f"Una pieza del bot no da señales: {nombre(str(dicho['servicio']) + '.service')}."
    elif tipo.startswith("actuacion:"):
        que, hacer = "El vigilante ha parado las entradas del bot.", DILO
        if tipo.endswith(":superada"):
            que, hacer = "El vigilante vio un límite roto, y el control de riesgo también.", DILO
        elif tipo.endswith(":en_conflicto"):
            que = "El vigilante y el control de riesgo no dicen lo mismo. El bot no abre."
    elif tipo.startswith("averia:"):
        que, hacer = f"Algo ha fallado dentro del bot, en «{limpio(dicho['que'], 80)}».", DILO
    elif tipo == "parametros":
        que, hacer = "El bot está parado: no puede usar sus parámetros de riesgo.", DILO
    elif tipo == "evento_fallido":
        que, hacer = "Un aviso interno del bot no se pudo atender.", DILO
    elif tipo == "motivos":
        que, hacer = "Al control de riesgo le falta algo, o ha dejado de faltarle.", ESPERA
    elif tipo == "liquidacion:incumple":
        que, hacer = "Una operación está demasiado cerca de que la cierren a la fuerza.", DILO
    elif tipo == "liquidacion:cumple":
        que, hacer = "La operación que estaba cerca de liquidarse vuelve a estar lejos.", NADA
    else:
        que, hacer = f"Alerta del bot: «{limpio(tipo, 80)}».", DILO
    where = f"\nMoneda: {limpio(simbolo, 40)}" if simbolo else ""
    return tipo, f"{que}{where}\n{_detalle(dicho)}{hacer}"


def _detalle(dicho: Mapping[str, Any]) -> str:
    """What may help whoever looks at it, in a line: short, and only if there is something."""
    said = next((dicho[k] for k in ("error", "detalle", "causa", "orden") if dicho.get(k)), None)
    return "" if said is None else f"Detalle: {limpio(said)}\n"


__all__ = ["BLOQUEOS", "DILO", "ESPERA", "MOTIVOS", "NADA", "UNIDADES", "alerta", "cabe", "gigas",
           "hora", "limpio", "nivel_de", "nombre", "sin_enlaces", "tipo_de"]  # fmt: skip
