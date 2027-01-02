"""What could be seen of the two accounts, when the following stops and what it says at the end
(``02`` §12.9.8). Here there are only figures: who follows the tomas brings them.

**What could not be looked at has not been passed.** A stop says one of three things: it is past its
limit with any delivery, with none, or it is not known. If it is not known, the account of the
centre decides whether to go on, and the result cannot be «viable» any more."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Final

from kbot.sombra.cuenta import CERO, Entre, Operacion, fija, suma
from kbot.sombra.reglas import CARTERA

PIEZAS: Final = ("A", "C", "P")
LIMITE: Final = CARTERA.paradas
MINIMO: Final = CARTERA.cobertura
REVISIONES: Final[tuple[date, ...]] = CARTERA.revisiones

# What each quarter has to have seen of each account.
DE_LA_PAREJA: Final = ("valor", "garantia", "ejecucion P", "vencimiento")
DE_LA_CARTERA: Final = (*DE_LA_PAREJA, "financiacion", "decision", "ejecucion A", "ejecucion C")

SEGURA: Final = "segura"
DESCARTADA: Final = "descartada"
DUDOSA: Final = "dudosa"


@dataclass
class Visto:
    """Of something that had to be seen: how much there was, and how much of it was."""

    hay: Decimal = CERO
    se_vio: Decimal = CERO
    racha: int = 0  # the longest time in a row without seeing it

    @property
    def parte(self) -> Decimal | None:
        return self.se_vio / self.hay if self.hay else None


def llega(que: str, visto: Visto) -> bool:
    """Whether a quarter has seen enough of it. If there was nothing to see, nothing is missing."""
    parte = visto.parte
    if parte is None:
        return True
    if que in {"valor", "garantia"}:
        return parte >= MINIMO.horas and visto.racha <= MINIMO.horas_seguidas
    minimos = {"financiacion": MINIMO.financiacion, "decision": MINIMO.decision, "vencimiento": 1}
    return parte >= minimos.get(que, MINIMO.ejecucion)


@dataclass(frozen=True)
class Mirada:
    """A stop, looked at once. ``pasa`` is what the centre says."""

    t: datetime
    parada: int
    piezas: tuple[str, ...]  # those that it ends
    que: str
    pasa: bool
    como: str
    cifra: Entre | None
    limite: Decimal


def _como(segura: bool, descartada: bool, *, acotan: bool) -> str:
    if not acotan:
        return DUDOSA
    return SEGURA if segura else DESCARTADA if descartada else DUDOSA


def por_valor(t: datetime, valor: Entre, mayor: Entre, *, acotan: bool) -> Mirada:
    """The first one. ``mayor`` has the highest hourly value of each purse until now."""
    hasta = Entre(*(LIMITE.valor * x for x in (mayor.centro, mayor.menor, mayor.mayor)))
    return Mirada(
        t, 1, PIEZAS, "el valor de la cuenta", valor.centro <= hasta.centro,
        _como(valor.mayor <= hasta.menor, valor.menor > hasta.mayor, acotan=acotan),
        valor, hasta.centro,
    )  # fmt: skip


def por_garantia(
    t: datetime, garantia: Entre, mantener: Decimal, *, testigo: bool, acotan: bool
) -> Mirada:
    """The second one. Of the forced pair, it is the test of the pair that has failed."""
    de = "la garantía de la pareja testigo" if testigo else "la garantía de la cartera"
    return Mirada(
        t, 2, ("P",) if testigo else PIEZAS, de, garantia.centro < mantener,
        _como(garantia.mayor < mantener, garantia.menor >= mantener, acotan=acotan),
        garantia, mantener,
    )  # fmt: skip


def por_lo_hecho(
    t: datetime, pieza: str, decidido: Decimal, hecho: Decimal, *, acotan: bool
) -> Mirada | None:
    """The third one, or None if nothing has been decided."""
    if not decidido:
        return None
    parte = hecho / decidido
    pasa = parte < LIMITE.hecho
    return Mirada(
        t, 3, (pieza,), f"lo hecho de lo decidido en {pieza}", pasa,
        _como(pasa, not pasa, acotan=acotan), fija(parte), LIMITE.hecho,
    )  # fmt: skip


# What is bought and sold in each market, its limit, and the pieces that live on it.
MERCADOS: Final[Mapping[str, tuple[Decimal, tuple[str, ...]]]] = {
    "perpetuo": (LIMITE.coste_perpetuo, ("A", "C")),
    "futuro": (LIMITE.coste_futuro, ("P",)),
    "contado": (LIMITE.coste_contado, ("P",)),
}


def por_coste(
    t: datetime, mercado: str, operaciones: Iterable[Operacion], *, acotan: bool
) -> Mirada | None:
    """The fourth one: what each side has cost, by its money, against the middle of its book."""
    suyas = [x.coste for x in operaciones if x.mercado == mercado]
    if not suyas:
        return None
    limite, piezas = MERCADOS[mercado]
    cuesta, dinero = suma(x.distancia + x.comision for x in suyas), suma(x.a_medio for x in suyas)
    medio = cuesta.por(dinero)
    if medio is None:  # the money that weighs it may be none
        centro = cuesta.centro / dinero.centro if dinero.centro else CERO
        return Mirada(
            t, 4, piezas, f"el coste por lado: {mercado}", centro > limite, DUDOSA, None, limite
        )  # fmt: skip
    return Mirada(
        t, 4, piezas, f"el coste por lado: {mercado}", medio.centro > limite,
        _como(medio.menor > limite, medio.mayor <= limite, acotan=acotan), medio, limite,
    )  # fmt: skip


def por_exceso(
    t: datetime, gasto: Entre, capital: Entre, *, que: str = "el exceso de coste", acotan: bool
) -> Mirada:
    """The fifth one, in points a year; and with the delay added, what «viable» asks for."""
    puntos = gasto.por(capital)
    if puntos is None:
        centro = 100 * gasto.centro / capital.centro if capital.centro > 0 else CERO
        return Mirada(t, 5, PIEZAS, que, centro > LIMITE.exceso, DUDOSA, None, LIMITE.exceso)
    puntos = Entre(100 * puntos.centro, 100 * puntos.menor, 100 * puntos.mayor)
    return Mirada(
        t, 5, PIEZAS, que, puntos.centro > LIMITE.exceso,
        _como(puntos.menor > LIMITE.exceso, puntos.mayor <= LIMITE.exceso, acotan=acotan),
        puntos, LIMITE.exceso,
    )  # fmt: skip


def por_kraken(t: datetime, que: str) -> Mirada:
    """The sixth one. It is written by hand, with its source."""
    return Mirada(t, 6, PIEZAS, que, True, SEGURA, None, CERO)


def trimestre(dia: date) -> int:
    """Which of the three it is of. The day of a review is the first one of the next."""
    return min(sum(dia >= r for r in REVISIONES), len(REVISIONES) - 1)


@dataclass
class Juicio:
    """Everything that has been looked at until now."""

    vistos: dict[str, list[dict[str, Visto]]] = field(default_factory=lambda: {
        cuenta: [{que: Visto() for que in cosas} for _ in REVISIONES]
        for cuenta, cosas in (("cartera", DE_LA_CARTERA), ("testigo", DE_LA_PAREJA))
    })  # fmt: skip
    dudosas: dict[tuple[int, str], Mirada] = field(default_factory=dict)  # the first of each one
    paradas: list[Mirada] = field(default_factory=list)  # those of the moment in which it ended
    cortado: str = ""  # why it ended before its time, if it was not a stop
    _seguidas: Counter[tuple[str, str]] = field(default_factory=Counter)  # without seeing it
    # Of A and of C: what was decided before it was rounded, rounded, and done on its day.
    dinero: dict[str, list[Decimal]] = field(
        default_factory=lambda: {"A": [CERO] * 3, "C": [CERO] * 3}
    )
    vueltas: dict[str, int] = field(default_factory=lambda: {"cartera": 0, "testigo": 0})

    def ve(self, cuenta: str, que: str, dia: date, cuanto: Decimal, *, se_ve: bool) -> None:
        """Something that had to be seen on a day, and whether it was."""
        suyo, clave = self.vistos[cuenta][trimestre(dia)][que], (cuenta, que)
        suyo.hay += cuanto
        suyo.se_vio += cuanto if se_ve else CERO
        # The time in a row does not end with the quarter.
        self._seguidas[clave] = 0 if se_ve else self._seguidas[clave] + 1
        suyo.racha = max(suyo.racha, self._seguidas[clave])

    def nada_que_ver(self, cuenta: str, que: str) -> None:
        """An hour with nothing open: what it is worth is known."""
        self._seguidas[cuenta, que] = 0

    def mira(self, miradas: Iterable[Mirada | None]) -> None:
        """All that are looked at at once. If one of them is past its limit, it ends there."""
        for mirada in miradas:
            if mirada is not None and mirada.como == DUDOSA:
                self.dudosas.setdefault((mirada.parada, mirada.que), mirada)
            if mirada is not None and mirada.pasa:
                self.paradas.append(mirada)

    def faltan(self, cuenta: str) -> list[tuple[int, str]]:
        """The quarters that have not seen enough, and of what."""
        return [
            (n + 1, que)
            for n, suyos in enumerate(self.vistos[cuenta])
            for que, visto in suyos.items()
            if not llega(que, visto)
        ]

    def sin_valor(self, hasta: int) -> bool:
        """The portfolio without a valid value in two of the quarters that have ended."""
        malos = sum(not llega("valor", x["valor"]) for x in self.vistos["cartera"][:hasta])
        return malos >= 2


@dataclass(frozen=True)
class Resultado:
    dice: str
    porque: tuple[str, ...]


NO_VIABLE: Final = "no viable"
SIN_CONCLUSION: Final = "sin conclusión"
VIABLE: Final = "viable"


def concluye(
    juicio: Juicio, ha_operado: Mapping[str, bool], con_demora: Mirada | None
) -> dict[str, Resultado]:
    """Of each piece, and of the portfolio, which is the worst of them. ``con_demora`` is the
    excess with what the delay has cost; None if it is not known, or the end has not come."""
    salida = {pieza: _de_la_pieza(pieza, juicio, ha_operado, con_demora) for pieza in PIEZAS}
    orden = (NO_VIABLE, SIN_CONCLUSION, VIABLE)
    peor = min((x.dice for x in salida.values()), key=orden.index)
    suyas = tuple(f"{p}: {x.dice}" for p, x in salida.items())
    return salida | {"cartera": Resultado(peor, suyas)}


def _de_la_pieza(
    pieza: str, juicio: Juicio, ha_operado: Mapping[str, bool], con_demora: Mirada | None
) -> Resultado:
    if juicio.paradas:
        suyas = [x for x in juicio.paradas if pieza in x.piezas]
        segura = any(x.como == SEGURA for x in suyas)
        dicen = tuple(f"parada {x.parada}, {x.que}: {x.como}" for x in suyas)
        return Resultado(
            NO_VIABLE if segura else SIN_CONCLUSION, dicen or ("se paró antes, por otra pieza",)
        )
    if juicio.cortado:
        return Resultado(SIN_CONCLUSION, (juicio.cortado,))
    faltan = [*_no_bastan(pieza, juicio, ha_operado)]
    if con_demora is None:
        faltan.append("no se sabe cuánto ha costado la demora, o no ha acabado")
    elif con_demora.como != DESCARTADA:
        faltan.append(f"{con_demora.que}: {con_demora.como}")
    if faltan:
        return Resultado(SIN_CONCLUSION, tuple(faltan))
    solo = pieza == "P" and not juicio.vueltas["cartera"]
    return Resultado(VIABLE, ("de la prima, solo la mecánica",) if solo else ())


def _no_bastan(pieza: str, juicio: Juicio, ha_operado: Mapping[str, bool]) -> Sequence[str]:
    """What keeps a piece that has reached the end from being «viable»."""
    salida = []
    if not ha_operado[pieza]:
        salida.append("no ha operado")
    cuentas = ("cartera", "testigo") if pieza == "P" else ("cartera",)
    for cuenta in cuentas:
        salida += [f"{cuenta}, trimestre {n}: {que}" for n, que in juicio.faltan(cuenta)]
    salida += [
        f"parada {m.parada}, {m.que}: dudosa"
        for m in juicio.dudosas.values()
        if pieza in m.piezas
    ]  # fmt: skip
    return salida
