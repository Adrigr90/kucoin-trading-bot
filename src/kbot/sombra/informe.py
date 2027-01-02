"""The report of the portfolio in the shadow, in Spanish, from the figures of ``resumen.json`` and
nothing else (``02`` §12.9.8). Each conclusion goes with what could be seen, what was supposed and
what is in doubt."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Any, Final

from kbot.sombra.cuenta import CONTEXTO

Cifras = Mapping[str, Any]

MESES: Final = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
NOMBRES: Final = {"cartera": "La cartera", "testigo": "La pareja testigo"}
PIEZAS: Final = {
    "A": "A, la tendencia", "C": "C, tranquilas contra nerviosas", "P": "P, la prima",
    "cartera": "**La cartera**",
}  # fmt: skip
PARTIDAS: Final = {
    "ejecucion": "Ejecución", "financiacion": "Financiación", "cargo": "Cargo por lo que falta",
    "conversiones": "Conversiones",
}  # fmt: skip
NO_SE_SABE: Final = "no se sabe"


def numero(x: str | None, decimales: int = 2) -> str:
    """As it is written in Spanish."""
    if x is None:
        return NO_SE_SABE
    redondo = Decimal(x).quantize(Decimal(1).scaleb(-decimales), ROUND_HALF_EVEN) + 0
    return f"{redondo:,}".translate(str.maketrans(",.", ".,"))


def dinero(x: str | None) -> str:
    return NO_SE_SABE if x is None else f"{numero(x)} USD"


def parte(x: str | Decimal | None, decimales: int = 2) -> str:
    return NO_SE_SABE if x is None else f"{numero(str(100 * Decimal(x)), decimales)} %"


def tramo(x: Cifras | None, acotan: bool = True) -> str:
    """A figure with its two ends, or saying that it has none."""
    if x is None:
        return NO_SE_SABE
    if not acotan:
        return f"{numero(x['centro'])} (sin cota)"
    if x["menor"] == x["mayor"]:
        return numero(x["centro"])
    return f"{numero(x['centro'])} (entre {numero(x['menor'])} y {numero(x['mayor'])})"


def dia(texto: str) -> str:
    d = date.fromisoformat(texto[:10])
    return f"{d.day} {MESES[d.month - 1]} {d.year}"


def instante(texto: str | None) -> str:
    return NO_SE_SABE if texto is None else (
        f"{dia(texto)}, {datetime.fromisoformat(texto):%H:%M} UTC"
    )  # fmt: skip


def tabla(cabeza: Sequence[str], filas: Iterable[Sequence[str]]) -> Iterator[str]:
    yield f"| {' | '.join(cabeza)} |"
    yield f"|{'---|' * len(cabeza)}"
    yield from (f"| {' | '.join(fila)} |" for fila in filas)
    yield ""


def lista(cosas: Iterable[str], nada: str) -> Iterator[str]:
    hay = [f"- {x}" for x in cosas]
    yield from hay or [nada]
    yield ""


def informe(c: Cifras) -> str:
    with localcontext(CONTEXTO):
        partes = (
            _cabeza, _que_dice, _valen, _sin_ganancia, _de_donde, _negociado, _visto, _paradas,
            _revisiones, _vencimientos, _prima, _tomas,
        )  # fmt: skip
        return "\n".join(linea for hace in partes for linea in hace(c)).rstrip() + "\n"


def _cabeza(c: Cifras) -> Iterator[str]:
    hasta = max(x["hasta"] for x in c["cuentas"].values())
    yield f"# La cartera 66, seguida en la sombra: hasta el {instante(hasta)}"
    yield ""
    yield (
        f"Lo escribe `kbot.sombra.rehace` con las cifras de `resumen.json`. Versión "
        f"`{c['version']}`, arranque el {dia(c['arranque'])}. Es dinero simulado: cada cuenta "
        f"empezó con {dinero(c['cuentas']['cartera']['capital'])}."
    )
    yield ""


def _que_dice(c: Cifras) -> Iterator[str]:
    yield "## Qué dice"
    yield ""
    if c["concluye"] is None:
        yield "**El seguimiento sigue: todavía no hay conclusión.**"
        yield ""
    else:
        filas = (
            (PIEZAS[x], f"**{d['dice']}**", "; ".join(d["porque"]) or "—")
            for x, d in c["concluye"].items()
        )
        yield from tabla(("", "Dice", "Por qué"), filas)
    yield (
        "«Viable» solo dice que se puede ejecutar a un coste parecido al supuesto. No dice que la "
        "cartera gane, ni autoriza a usar dinero real. Y todo vale solo para lo que se pudo mirar."
    )
    yield ""


def _valen(c: Cifras) -> Iterator[str]:
    yield "## Lo que valen las cuentas"
    yield ""
    suyas = list(c["cuentas"].values())

    def fila(que: str, de: str, unidad: str) -> Sequence[str]:
        cifras = [tramo(x[de], x["acotan"]) for x in suyas]
        return que, *(x if x == NO_SE_SABE else f"{x} {unidad}" for x in cifras)

    cambian = [
        str(Decimal(x["valor"]["centro"]) - Decimal(x["capital"])) for x in suyas
    ]  # fmt: skip
    filas = [
        ("Hasta", *(instante(x["hasta"]) for x in suyas)),
        fila("Valor", "valor", "USD"),
        ("Cambio desde el principio", *map(dinero, cambian)),
        fila("Exceso de coste sobre el estudio, S", "exceso", "USD"),
        fila("Lo que ha costado la demora, D", "demora", "USD"),
        fila("Capital por tiempo, K", "k", "USD·año"),
        fila("**Exceso al año** (el límite de la cartera es 2,1)", "puntos", "puntos"),
        fila("El mismo, con la demora", "puntos_con_demora", "puntos"),
    ]
    yield from tabla(("", *(NOMBRES[x] for x in c["cuentas"])), filas)
    yield from lista(
        (
            f"{NOMBRES[cuenta]}: desde el {instante(d['t'])} no hay cota ({d['porque']})."
            for cuenta, x in c["cuentas"].items()
            for d in x["dudas"]
        ),
        "Las cifras entre paréntesis son las de las dos cuentas de fuera: lo que fuera la entrega "
        "de cada trimestral, la cuenta está entre ellas.",
    )


def _sin_ganancia(c: Cifras) -> Iterator[str]:
    """What is known of whether it earns, which is almost nothing."""
    x = c["cuentas"]["cartera"]["de_un_dia_a_otro"]
    if x is None:
        yield "Todavía no hay días para decir cuánto cambia de uno a otro."
    else:
        yield (
            f"De un día a otro, la cartera ha cambiado de media {dinero(x['media'])}, con un error "
            f"de ±{dinero(x['error'])} ({x['dias']} días). Con tan poco tiempo eso no dice si gana "
            "o pierde, y de ahí no sale ninguna decisión aparte de la parada 1."
        )
    yield ""


def _de_donde(c: Cifras) -> Iterator[str]:
    yield "## De dónde sale el exceso de coste"
    yield ""
    suyas = list(c["cuentas"].values())
    filas = (
        (nombre, *(f"{tramo(x['partidas'][de], x['acotan'])} USD" for x in suyas))
        for de, nombre in PARTIDAS.items()
    )
    yield from tabla(("", *(NOMBRES[x] for x in c["cuentas"])), filas)
    yield (
        "La financiación a favor cuenta como cero: lo de verdad es "
        f"{dinero(suyas[0]['financiacion'])} por encima del estudio. En horas sin su tasa se han "
        f"supuesto {dinero(suyas[0]['supuesto'])}."
    )
    yield ""


def _negociado(c: Cifras) -> Iterator[str]:
    yield "## Lo que se ha negociado"
    yield ""
    filas = []
    for cuenta, x in c["cuentas"].items():
        for mercado, m in x["mercados"].items():
            cuesta, a_medio = Decimal(m["distancia"]) + Decimal(m["comision"]), m["a_medio"]
            lado = cuesta / Decimal(a_medio) if Decimal(a_medio) else None
            cobra = Decimal(m["estudio"]) / Decimal(a_medio) if Decimal(a_medio) else None
            filas.append((
                NOMBRES[cuenta], mercado, str(m["operaciones"]), dinero(a_medio),
                dinero(m["distancia"]), dinero(m["comision"]), parte(lado, 3), parte(cobra, 3),
            ))  # fmt: skip
    if not filas:
        yield "Nada todavía."
        yield ""
        return
    cabeza = ("Cuenta", "Mercado", "Operaciones", "Dinero", "Distancia al precio medio",
              "Comisión", "Coste por lado", "En el estudio")  # fmt: skip
    yield from tabla(cabeza, filas)
    for pieza, d in c["dinero"].items():
        if Decimal(d["redondeado"]):
            parte_hecha = Decimal(d["hecho"]) / Decimal(d["redondeado"])
            yield (
                f"- {PIEZAS[pieza]}: decididos {dinero(d['decidido'])}; al redondear al paso de "
                f"cada contrato, {dinero(d['redondeado'])}; hechos en su día {dinero(d['hecho'])} "
                f"({parte(parte_hecha)})."
            )
    yield ""


def _visto(c: Cifras) -> Iterator[str]:
    yield "## Qué se ha podido ver"
    yield ""
    filas = []
    for cuenta, trimestres in c["visto"].items():
        for n, cosas in enumerate(trimestres, 1):
            for que, v in cosas.items():
                if v["parte"] is not None:
                    bien = "sí" if v["llega"] else "**no**"
                    filas.append((NOMBRES[cuenta], str(n), que, parte(v["parte"]),
                                  str(v["racha"]), bien))  # fmt: skip
    cabeza = ("Cuenta", "Trimestre", "Qué", "Visto", "Más seguidas sin ver", "Llega")
    yield from tabla(cabeza, filas)


def _paradas(c: Cifras) -> Iterator[str]:
    yield "## Las paradas"
    yield ""

    def dice(x: Cifras) -> str:
        cifra = "" if x["cifra"] is None else f": {tramo(x['cifra'])}, límite {numero(x['limite'])}"
        return f"Parada {x['parada']}, {x['que']} ({instante(x['t'])}), {x['como']}{cifra}."

    yield from lista(map(dice, c["paradas"]), "No ha saltado ninguna.")
    if c["cortado"]:
        yield f"Se ha cortado: {c['cortado']}."
        yield ""
    if c["dudosas"]:
        yield "No se pueden dar por pasadas:"
        yield ""
        yield from lista(map(dice, c["dudosas"]), "")
    cerca = c["cuentas"]["cartera"]["lo_mas_cerca"]
    if cerca["valor"] is not None:
        yield (
            f"Lo más bajo que se ha visto la cartera es el {parte(cerca['valor'])} de su mayor "
            "valor (para en el 90 %)."
        )
    for cuenta, x in c["cuentas"].items():
        veces = x["lo_mas_cerca"]["garantia"]
        if veces is not None:
            yield (
                f"{NOMBRES[cuenta]}: la garantía ha sido, en lo peor que se ha visto, "
                f"{numero(veces)} veces la que hace falta para mantener."
            )
    yield ""


def _revisiones(c: Cifras) -> Iterator[str]:
    if not c["revisiones"]:
        return
    yield "## Las revisiones"
    yield ""
    filas = [
        (dia(r["dia"]), str(x["parada"]), x["que"], tramo(x["cifra"]), numero(x["limite"], 3),
         x["como"])
        for r in c["revisiones"]
        for x in r["miradas"]
    ]  # fmt: skip
    yield from tabla(("Día", "Parada", "Qué", "Cifra", "Límite", "Sale"), filas)


def _vencimientos(c: Cifras) -> Iterator[str]:
    if not c["entregas"]:
        return
    yield "## Los vencimientos"
    yield ""
    filas = []
    for x in c["entregas"]:
        usada = x["usada"]
        oficial = dinero(usada["centro"]) if usada["oficial"] else "no se tiene"
        if usada["oficial"] and not x["dentro"]:
            oficial += " (fuera del intervalo)"
        filas.append((NOMBRES[x["cuenta"]], x["contrato"], tramo(x["estimada"]),
                      "sí" if x["estimada"]["cubierta"] else "**no**", oficial))  # fmt: skip
    cabeza = ("Cuenta", "Contrato", "Entrega estimada", "Con sus treinta minutos", "La oficial")
    yield from tabla(cabeza, filas)


def _prima(c: Cifras) -> Iterator[str]:
    yield "## La prima"
    yield ""
    x, vueltas = c["primas"], {k: v["vueltas"] for k, v in c["cuentas"].items()}
    yield (
        f"La cartera la ha mirado {x['miradas']} veces y pagaba bastante en {x['pagan']}. Otras "
        f"{x['sin_mirar']} no se pudo mirar, y en {x['no_caben']} no cabía en los libros. Vueltas "
        f"enteras, de abrir a vencer: {vueltas['cartera']} de la cartera y {vueltas['testigo']} de "
        "la pareja testigo."
    )
    yield ""


def _tomas(c: Cifras) -> Iterator[str]:
    yield "## De qué sale"
    yield ""
    for clase, x in c["tomas"].items():
        yield (
            f"- {x['cuantas']} tomas de la clase «{clase}»: la primera, la del "
            f"{instante(x['primera'])}; la última, la del {instante(x['ultima'])}."
        )
    cambios = [dia(x["desde"]) for x in c["comisiones"][1:]]
    if cambios:
        yield f"- La tabla de comisiones de Kraken ha cambiado el {', el '.join(cambios)}."
    yield ""
    yield "Huellas de lo que se ha rehecho:"
    yield ""
    yield from (f"- `{nombre}`: `{x}`" for nombre, x in c["huellas"].items())
    yield ""
