"""Who follows the portfolio 66 (``02`` §12.9): it looks at the tomas one by one and does, in two
accounts, what the reader has decided and what the rules of the pair say.

**There is no state to lose.** All of it is made again each time, from the start, with the same
captures: the same files give the same bytes, whatever the order in which they came.

**Nothing is decided with what came later** (SB5). What decides an order is known before the book
that it is paid with is asked for. The only things that are looked for further on are facts, not
decisions: the minutes of a delivery and the opening of a day.

Two accounts: «cartera», which is the one that is judged, and «testigo», the forced pair of
§12.9.7, which has nothing else."""

from __future__ import annotations

import functools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any, Final

from kbot.sombra import juicio
from kbot.sombra.captura import CON_FECHA, con_fecha
from kbot.sombra.cuenta import (
    CERO,
    HORA,
    MONEDAS,
    Cuenta,
    Entre,
    Entrega,
    Oferta,
    Valoracion,
    cabe,
    fija,
    recorre,
)
from kbot.sombra.juicio import REVISIONES, Juicio, Mirada
from kbot.sombra.reglas import CARTERA, es_europeo, se_negocia, se_puede_abrir
from kbot.sombra.toma import Libro, Toma, numero, tomas

EJECUCION: Final = CARTERA.ejecucion
DIA: Final = timedelta(days=1)
MINUTO: Final = timedelta(minutes=1)
UNO: Final = Decimal(1)
FINAL: Final[date] = REVISIONES[-1]  # everything is closed
ULTIMO: Final[date] = CARTERA.ultimo_cierre
JUEVES: Final = 3
VENCE: Final = 8  # the hour of an expiry
LIQUIDA: Final = timedelta(minutes=20)  # Kraken may take fifteen to settle it
# What is counted to decide on a pair: the spot at each side, and the future when it is sold and
# when it expires. To follow with the next one, the coins are already there.
AL_ABRIR: Final = 2 * EJECUCION.contado_al_decidir + 2 * EJECUCION.comision_futuros
AL_ENCADENAR: Final = EJECUCION.contado_al_decidir + 2 * EJECUCION.comision_futuros


class NoCuadra(Exception):
    """What the reader decided is not of these captures."""


def a_las(dia: date, hora: int = 0, minuto: int = 0) -> datetime:
    return datetime.combine(dia, time(hora, minuto), UTC)


def vence_el(contrato: str) -> datetime:
    m = CON_FECHA.fullmatch(contrato)
    if m is None:
        raise ValueError(contrato)
    return a_las(date(2000 + int(m[2]), int(m[3]), int(m[4])), VENCE)


def al_paso(cantidad: Decimal, paso: Decimal) -> Decimal:
    """Towards zero, to what the contract admits."""
    return (cantidad / paso).to_integral_value(ROUND_DOWN) * paso


# What others say: the reader, and who writes an official figure.


@dataclass(frozen=True)
class Semana:
    toma: str
    compra: tuple[str, ...]
    vende: tuple[str, ...]
    ka: Decimal
    kc: Decimal


@dataclass(frozen=True)
class Decisiones:
    """What the reader wrote, and with which toma: the weights of A for each day; the contracts of C
    and the two sizes for each week."""

    dias: Mapping[date, tuple[str, Mapping[str, Decimal]]]
    semanas: Mapping[date, Semana]


@dataclass(frozen=True)
class Declarado:
    """What is written by hand, each with its source: official deliveries, and the sixth stop."""

    entregas: Mapping[str, Decimal] = field(default_factory=dict)
    sexta: tuple[date, str] | None = None


# The contracts.


def _tabla(contrato: Mapping[str, Any]) -> tuple[tuple[Decimal, Decimal, Decimal], ...]:
    """The margins that Kraken asks a European client for: from how much money, to open and to
    maintain. Nothing if it does not say them, or if one of them is not a number."""
    dicho: Any = contrato.get("marginSchedules")
    for campo in ("europa", "retail"):
        dicho = dicho.get(campo) if isinstance(dicho, Mapping) else None
    filas = []
    for x in dicho if isinstance(dicho, list) else []:
        campos = ("numNonContractUnits", "initialMargin", "maintenanceMargin")
        desde, abrir, mantener = (
            numero(x.get(c)) if isinstance(x, Mapping) else None for c in campos
        )
        if desde is None or abrir is None or mantener is None or min(abrir, mantener) <= 0:
            return ()
        filas.append((desde, abrir, mantener))
    return tuple(sorted(filas))


class Mercado:
    """What is known of the contracts: what the last daily toma says of them, and the last step and
    the last table of each one."""

    def __init__(self) -> None:
        self.contratos: Mapping[str, Mapping[str, Any]] = {}
        self.pasos: dict[str, Decimal] = {}
        self.niveles: dict[str, tuple[tuple[Decimal, Decimal, Decimal], ...]] = {}

    def aprende(self, toma: Toma) -> None:
        if not toma.instruments:
            return
        self.contratos = toma.instruments
        for s, x in toma.instruments.items():
            decimales = x.get("contractValueTradePrecision")
            if isinstance(decimales, int) and not isinstance(decimales, bool):
                self.pasos[s] = UNO.scaleb(-decimales)
            self.niveles[s] = _tabla(x)

    def libro(self, toma: Toma, contrato: str) -> Libro | None:
        """Its book in a toma, if it is one and the contract is being traded."""
        suyo, ahora = self.contratos.get(contrato), toma.tickers.get(contrato)
        if suyo is None or ahora is None or contrato not in self.pasos:
            return None
        if not se_negocia(suyo) or ahora.get("suspended") or ahora.get("postOnly"):
            return None
        libro = toma.libro(contrato)
        # In a daily toma, one that was asked for before everything that decides was there.
        return None if libro is None or libro.pedido < toma.decidida else libro

    def europeo(self, contrato: str) -> bool:
        return es_europeo(self.contratos.get(contrato, {}))


# What has to be done and is not done yet.


@dataclass
class Pendiente:
    """A contract that C does not have yet as its week says."""

    signo: int  # bought, sold, or nothing of it
    decidido: Decimal = CERO
    destino: Decimal | None = None  # of the first day in which it has a book
    mirado: bool = False


@dataclass
class Plan:
    """Of the pair of a coin."""

    abre: tuple[date, str] | None = None  # decided at 00:00 for 01:00
    encadena: str = ""  # decided at 07:00 for 08:20; the forced pair looks for it then
    probado: date | None = None  # the last day in which it was tried to open it


SIEMPRE: Final = "siempre"


@dataclass(frozen=True)
class Orden:
    """Of A or of C, in a daily toma."""

    pieza: str
    contrato: str
    decidido: Decimal  # the position that is due, before it is rounded
    tenia: Decimal
    pide: Decimal
    libro: Libro | None
    medio: Decimal  # of its book; the last price that is known if there is none
    tocaba: date
    primera: bool = True  # the first time that it is looked for
    nueva: bool = True  # the first time that it can be done


@dataclass(frozen=True)
class Balance:
    """The figures of an account up to an instant."""

    hasta: datetime
    valor: Entre
    exceso: Entre
    k: Entre
    demora: Entre | None
    acotan: bool


@dataclass(frozen=True)
class Revision:
    dia: date
    cartera: Balance
    testigo: Balance
    miradas: tuple[Mirada, ...]


class Seguidor:
    """The two accounts, toma by toma."""

    def __init__(
        self,
        arranque: date,
        decisiones: Decisiones,
        minutos: Callable[[date], Mapping[str, Mapping[datetime, tuple[Decimal, Decimal]]]],
        declarado: Declarado | None = None,
    ):
        self.arranque = self.hora = a_las(arranque)
        self.decisiones, self.minutos = decisiones, minutos
        self.declarado = declarado or Declarado()
        self.cartera = Cuenta("cartera", CARTERA.capital, self.arranque)
        self.testigo = Cuenta("testigo", CARTERA.capital, self.arranque)
        self.mercado, self.juicio = Mercado(), Juicio()
        self.revisiones: list[Revision] = []
        self.finales: dict[str, Balance] = {}  # of each account, when it has closed everything
        self.diario: list[dict[str, Any]] = []  # what was decided, and why something was not done
        self.entregas: list[tuple[str, str, Entrega, Entrega]] = []  # the estimated and the used
        self.aperturas: dict[tuple[str, date], Decimal] = {}
        self._sin_apertura: set[tuple[str, date]] = set()
        # The value of each account at the last hours, and when it was known.
        self._valores: dict[str, dict[datetime, tuple[datetime, Decimal]]] = {
            c.nombre: {} for c in self._todas
        }
        self._mayor = fija(CARTERA.capital)  # the highest hourly value of each purse
        self._planes = {c.nombre: {m: Plan() for m in MONEDAS} for c in self._todas}
        self._semana: date | None = None
        self._pendientes: dict[str, Pendiente] = {}
        self._ausentes: frozenset[str] = frozenset()  # of the last daily toma
        self._cerrados: set[tuple[str, str]] = set()  # looked for on the last day
        self._visto = date.min  # the last day of a daily toma
        self._por_revisar = [r for r in REVISIONES[:-1] if r > arranque]
        self._empieza()

    @property
    def _todas(self) -> tuple[Cuenta, Cuenta]:
        return self.cartera, self.testigo

    @property
    def vivas(self) -> list[Cuenta]:
        """Those that have not closed everything."""
        return [c for c in self._todas if c.nombre not in self.finales]

    @property
    def acabado(self) -> bool:
        return bool(self.juicio.paradas or self.juicio.cortado or not self.vivas)

    # The tomas, in order.

    def mira(self, toma: Toma) -> None:
        if toma.de >= self.arranque:
            self.pasan_las_horas(toma.de)
        if self.acabado:
            self._ve_aperturas(toma)
            return
        en_punto = toma.clase == "horaria" and toma.de == self.hora
        if not en_punto:
            self._revisa_si_toca()
        marcas = {s: p for s in toma.tickers if (p := toma.marca(s)) is not None}
        indices = {m: p for m in MONEDAS if (p := toma.indice(m)) is not None}
        self.mercado.aprende(toma)
        for c in self.vivas:
            c.sabe(toma.huella, marcas, indices)
            c.niveles.update(self.mercado.niveles)
        if toma.de < self.arranque:  # the accounts are still empty
            if toma.clase == "horaria" and toma.de.minute == 0:
                for c in self._todas:
                    self._valores[c.nombre][toma.de] = (toma.acabada, CARTERA.capital)
            return
        if en_punto:
            tasas = {s: x for s in toma.tickers if (x := toma.tasa(s)) is not None}
            for c in self.vivas:
                c.empieza_la_hora(tasas)
        if toma.clase == "diaria":
            self._del_dia(toma)
        else:
            for c in self.vivas:
                for moneda in MONEDAS:
                    self._de_la_pareja(c, moneda, toma)
        cierran = {c.nombre: c.ultimo for c in self.vivas if toma.de >= a_las(FINAL) and c.vacia}
        vivas, miradas = self.vivas, list[Mirada]()
        for c in vivas:
            miradas += self._valora(c, toma, marcas, indices, en_punto=en_punto)
        self.juicio.mira(miradas)
        for c in vivas:
            if c.nombre in cierran:
                self.finales[c.nombre] = self._balance(c, cierran[c.nombre])
        if en_punto and not self.acabado:
            self._mira_la_prima(toma)
            self._revisa_si_toca()
        self._ve_aperturas(toma)

    def pasan_las_horas(self, hasta: datetime) -> None:
        """Every whole hour that ends up to ``hasta``, and what happens when it does."""
        while self.hora + HORA <= hasta and not self.acabado:
            self._revisa_si_toca()
            if self.acabado:
                return
            for c in self.vivas:
                self._ve_la_hora(c, None)
                antes = dict(c.financiado)
                c.acaba_la_hora()
                for sabida, cuanto in c.financiado.items():
                    if c is self.cartera and cuanto > antes[sabida]:
                        self.juicio.ve(
                            c.nombre, "financiacion", self.hora.date(), cuanto - antes[sabida],
                            se_ve=sabida,
                        )  # fmt: skip
                if self.hora.hour == 1:
                    self._no_se_pudo_abrir(c)
            self.hora += HORA
            if self.hora.hour == 0:
                self._acaba_el_dia(self.hora.date() - DIA)
            for c in self.vivas:
                self._vencen(c)
                if self.hora == a_las(FINAL) and c.vacia:
                    self.finales[c.nombre] = self._balance(c, self.hora)
                if self.hora == a_las(ULTIMO + DIA):
                    self._se_dan_por_retirados(c)
            if self.declarado.sexta and self.hora >= a_las(self.declarado.sexta[0]):
                self.juicio.mira([juicio.por_kraken(self.hora, self.declarado.sexta[1])])
            self._empieza()

    def acaba(self, hasta: datetime | None) -> None:
        """There are no more tomas: the hours that were left without one, and the last review."""
        if hasta is not None:
            self.pasan_las_horas(hasta)
        if not self.acabado:
            self._revisa_si_toca()
        elif not self.vivas and not self.juicio.paradas:
            self._revisa(FINAL)

    def _empieza(self) -> None:
        """What was open when the hour began, and that its toma has not come yet."""
        self._abierto = {c.nombre: (not c.vacia, bool(c.futuros)) for c in self._todas}
        self._miradas: set[str] = set()

    def _nota(self, t: datetime, c: Cuenta, que: str, **datos: Any) -> None:
        self.diario.append({"t": t, "cuenta": c.nombre, "que": que} | datos)

    @staticmethod
    def _t(c: Cuenta, t: datetime) -> datetime:
        """If two tomas overlap, what the second one does is written after the first one."""
        return max(t, c.ultimo)

    def _capital(self, c: Cuenta, dia: date, sabido: datetime) -> Decimal | None:
        """E: what the account was worth at 00:00, or at the last of the three hours before, if it
        was known at that instant."""
        for h in range(4):
            cuando, valor = self._valores[c.nombre].get(a_las(dia) - h * HORA, (None, CERO))
            if cuando is not None and cuando <= sabido:
                return valor
        return None

    # A and C: once a day.

    def _del_dia(self, toma: Toma) -> None:
        dia, c = toma.de.date(), self.cartera
        ayer = dia - DIA
        if not toma.instruments:
            self._nota(toma.acabada, c, "sin contratos")
            return  # it is as if it had not come: the day ends without having been seen
        con_vela = frozenset(s for s, velas in toma.dias.items() if ayer in velas)
        if dia < FINAL:
            self._visto = dia
            abrir = {s for s, x in toma.instruments.items() if se_puede_abrir(x)}
            tiene = {s for s in c.futuros if s.startswith("PF_")}
            suyas = CARTERA.contratos.con_vela_de_ayer * len(abrir)
            se_ve = bool(abrir) and tiene <= con_vela and len(abrir & con_vela) >= suyas
            self.juicio.ve("cartera", "decision", dia, UNO, se_ve=se_ve)
        self._retira_los_que_faltan(toma)
        if c not in self.vivas:
            return
        if dia >= FINAL:
            self._opera(toma, self._de_cierre(toma))
            return
        semana, pesos = self._decidido(toma, dia)
        capital = self._capital(c, dia, toma.empezada)
        if capital is None:
            self._nota(toma.acabada, c, "sin capital")
            return
        ordenes = self._de_c(toma, dia, con_vela, semana.kc * capital)
        ordenes += self._de_a(toma, dia, con_vela, pesos, semana.ka * capital)
        self._opera(toma, ordenes)

    def _decidido(self, toma: Toma, dia: date) -> tuple[Semana, Mapping[str, Decimal]]:
        """What the reader says for a day, which has to be of this same toma. With the first one of
        a week, what C has to change."""
        lunes = dia - dia.weekday() * DIA
        semana, del_dia = self.decisiones.semanas.get(lunes), self.decisiones.dias.get(dia)
        if semana is None or del_dia is None or del_dia[0] != toma.huella:
            raise NoCuadra(f"{dia}: no hay decisión de la toma {toma.huella[:12]}")
        if self._semana != lunes:
            if semana.toma != toma.huella:
                raise NoCuadra(f"semana del {lunes}: no es de la toma {toma.huella[:12]}")
            self._semana = lunes
            signos = dict.fromkeys(semana.compra, 1) | dict.fromkeys(semana.vende, -1)
            suyos = self.cartera.de_la_pieza("C")
            self._pendientes = {
                s: Pendiente(signos.get(s, 0)) for s in sorted({*signos, *suyos})
            }  # fmt: skip
        return semana, del_dia[1]

    def _precio(self, toma: Toma, contrato: str, libro: Libro | None) -> Decimal:
        """That of its book; to weigh what cannot be done, the last one that is known."""
        if libro is not None:
            return libro.medio
        marca = self.cartera.marcas.get(contrato)
        return toma.dias[contrato][toma.de.date() - DIA].cierra if marca is None else marca

    def _de_c(
        self, toma: Toma, dia: date, con_vela: frozenset[str], capital: Decimal
    ) -> list[Orden]:
        """What is left of the change of the week, until Thursday, with the quantity of the first
        day in which each contract can be looked at."""
        ordenes = []
        for s, p in self._pendientes.items() if dia.weekday() <= JUEVES else ():
            if s not in con_vela:
                self._nota(toma.acabada, self.cartera, "sin vela", pieza="C", contrato=s)
                continue
            libro = self.mercado.libro(toma, s)
            medio = self._precio(toma, s, libro)
            nueva = p.destino is None and libro is not None
            if p.destino is None:
                p.decidido = p.signo * EJECUCION.parte_c * capital / medio
            if nueva:
                p.destino = al_paso(p.decidido, self.mercado.pasos[s])
            tiene = self.cartera.tiene("C", s)
            destino = p.decidido if p.destino is None else p.destino
            ordenes.append(
                Orden("C", s, p.decidido, tiene, destino - tiene, libro, medio,
                      dia - dia.weekday() * DIA, primera=not p.mirado, nueva=nueva)
            )  # fmt: skip
            p.mirado = True
        return ordenes

    def _de_a(
        self, toma: Toma, dia: date, con_vela: frozenset[str], pesos: Mapping[str, Decimal],
        capital: Decimal,
    ) -> list[Orden]:  # fmt: skip
        """Every day, what has gone away from what is due."""
        ordenes, suyos = [], self.cartera.de_la_pieza("A")
        for s in sorted({*pesos, *suyos}):
            if s not in con_vela:
                self._nota(toma.acabada, self.cartera, "sin vela", pieza="A", contrato=s)
                continue
            libro = self.mercado.libro(toma, s)
            medio = self._precio(toma, s, libro)
            toca, tiene = pesos.get(s, CERO) * capital / medio, suyos.get(s, CERO)
            if toca and abs(toca - tiene) <= EJECUCION.banda_a * toca:
                continue
            destino = al_paso(toca, self.mercado.pasos[s]) if libro is not None else toca
            ordenes.append(Orden("A", s, toca, tiene, destino - tiene, libro, medio, dia))
        return ordenes

    def _de_cierre(self, toma: Toma) -> list[Orden]:
        """The last Monday, and then until Friday what could not be closed: no candle is needed to
        go out."""
        ordenes = []
        for pieza in ("C", "A"):
            for s, tiene in sorted(self.cartera.de_la_pieza(pieza).items()):
                libro, primera = self.mercado.libro(toma, s), (pieza, s) not in self._cerrados
                self._cerrados.add((pieza, s))
                medio = libro.medio if libro is not None else self.cartera.marcas[s]
                ordenes.append(
                    Orden(pieza, s, CERO, tiene, -tiene, libro, medio, FINAL, primera, primera)
                )
        return ordenes

    def _opera(self, toma: Toma, ordenes: Sequence[Orden]) -> None:
        """All of them when the last book that they need had come: first those of C."""
        c, dia = self.cartera, toma.de.date()
        llegan = [o.libro.recibido for o in ordenes if o.libro is not None and o.pide]
        t = self._t(c, max(llegan, default=toma.acabada))
        ofertas = dict[str, Oferta]()
        for o in ordenes:
            neta = c.futuros[o.contrato].neta if o.contrato in c.futuros else CERO
            # To one that is not for Europe any more, it can only be got out of.
            reduce = neta * o.pide < 0 and abs(o.pide) <= abs(neta)
            libro = o.libro if reduce or self.mercado.europeo(o.contrato) else None
            hecho = CERO
            if libro is not None and o.pide:
                oferta = ofertas.setdefault(o.contrato, Oferta(libro))
                hecho = c.opera(t, o.pieza, o.contrato, oferta, o.pide, o.tocaba, o.decidido)
            if hecho:
                self._sin_apertura.add((o.contrato, o.tocaba))
            dinero = abs(o.pide) * o.medio
            if o.primera:
                self.juicio.ve(
                    "cartera", f"ejecucion {o.pieza}", dia, dinero, se_ve=libro is not None
                )
            if o.nueva and libro is not None:
                cifras = (abs(o.decidido - o.tenia) * o.medio, dinero, abs(hecho) * o.medio)
                suyo = self.juicio.dinero[o.pieza]
                self.juicio.dinero[o.pieza] = [a + b for a, b in zip(suyo, cifras, strict=True)]
            if (
                o.pieza == "C"
                and c.tiene("C", o.contrato) == o.tenia + o.pide
                and libro is not None
            ):
                self._pendientes.pop(o.contrato, None)
            if hecho != o.pide or o.decidido != o.tenia + o.pide:
                self._nota(
                    t, c, "no todo", pieza=o.pieza, contrato=o.contrato, decidido=o.decidido,
                    tenia=o.tenia, pide=o.pide, hecho=hecho, medio=o.medio,
                    libro=libro is not None,
                )  # fmt: skip

    def _ve_aperturas(self, toma: Toma) -> None:
        """What the delay is measured against: the opening of the day in which each order was due,
        from the first toma that brings it."""
        if toma.clase != "diaria" or not self._sin_apertura:
            return
        for contrato, dia in sorted(self._sin_apertura):
            vela = toma.dias.get(contrato, {}).get(dia)
            if vela is not None:
                self.aperturas[contrato, dia] = vela.abre
                self._sin_apertura.discard((contrato, dia))

    def _retira_los_que_faltan(self, toma: Toma) -> None:
        """One that is not in the list for the second daily toma in a row."""
        faltan = frozenset(s for c in self.vivas for s in c.futuros if s not in toma.instruments)
        for c in self.vivas:
            for s in sorted(faltan & self._ausentes & c.futuros.keys()):
                c.retira(self._t(c, toma.decidida), s)
        self._ausentes = faltan

    def _se_dan_por_retirados(self, c: Cuenta) -> None:
        """What could not be closed by the last Friday."""
        for s in sorted(c.futuros):
            if s.startswith("FF_"):
                dinero = abs(c.futuros[s].neta) * c.marcas[s]
                self.juicio.ve(c.nombre, "ejecucion P", ULTIMO, dinero, se_ve=False)
            c.retira(self.hora, s)
        for moneda in MONEDAS:
            if c.monedas(moneda):
                dinero = c.bolsas["centro"].monedas[moneda] * c.indices[moneda]
                self.juicio.ve(c.nombre, "ejecucion P", ULTIMO, dinero, se_ve=False)
                c.retira_monedas(self.hora, moneda)
        self.finales[c.nombre] = self._balance(c, self.hora)

    # The pairs: each hour.

    def _trimestral(self, toma: Toma, moneda: str) -> str:
        """The nearest one with thirty days ahead."""
        for s in con_fecha({"tickers": list(toma.tickers.values())}, moneda):
            if vence_el(s) - toma.de >= EJECUCION.dias_por_delante * DIA:
                return s
        return ""

    def _los_dos(
        self, toma: Toma, moneda: str, contrato: str, *, abre: bool = True
    ) -> tuple[Libro, Libro] | None:
        """The books of spot and of the future, if they came together."""
        contado, futuro = toma.contado(moneda), self.mercado.libro(toma, contrato)
        if contado is None or futuro is None or (abre and not self.mercado.europeo(contrato)):
            return None
        entre = timedelta(seconds=EJECUCION.segundos_entre_libros)
        return (contado, futuro) if abs(contado.recibido - futuro.recibido) < entre else None

    def _cuantas(self, capital: Decimal, contado: Libro, contrato: str) -> Decimal:
        return al_paso(EJECUCION.parte_p * capital / contado.medio, self.mercado.pasos[contrato])

    def _mira_la_prima(self, toma: Toma) -> None:
        """At 00:00, whether a pair is opened at 01:00; at 07:00 of the day in which it expires,
        whether another one follows."""
        c, dia = self.cartera, toma.de.date()
        if dia >= CARTERA.sin_parejas_desde or c not in self.vivas:
            return
        for moneda in MONEDAS:
            plan, pareja = self._planes[c.nombre][moneda], c.parejas.get(moneda)
            if toma.de.hour == 0 and c.libre(moneda):
                contrato = self._paga(toma, moneda, AL_ABRIR)
                plan.abre = (dia, contrato) if contrato else None
            elif (
                toma.de.hour == VENCE - 1
                and pareja is not None
                and pareja.contrato in c.futuros
                and vence_el(pareja.contrato).date() == dia
            ):
                plan.encadena = self._paga(toma, moneda, AL_ENCADENAR)

    def _paga(self, toma: Toma, moneda: str, comisiones: Decimal) -> str:
        """The contract, if what its book pays over that of spot is worth it."""
        c, contrato = self.cartera, self._trimestral(toma, moneda)
        libros = self._los_dos(toma, moneda, contrato) if contrato else None
        capital = self._capital(c, toma.de.date(), toma.acabada)
        datos = {"moneda": moneda, "contrato": contrato}
        if libros is None or capital is None:
            self._nota(toma.acabada, c, "prima sin mirar", **datos)
            return ""
        contado, futuro = libros
        q = self._cuantas(capital, contado, contrato)
        if not q or not cabe(contado, q) or not cabe(futuro, -q):
            self._nota(toma.acabada, c, "prima que no cabe", cantidad=q, **datos)
            return ""
        pide = recorre(contado.ventas, q, contado.medio)[1]
        da = recorre(futuro.compras, q, futuro.medio)[1]
        # Without dividing: what pays exactly the threshold is not above it by its last digit.
        gana = (da - pide * (1 + comisiones)) * 365 * (DIA // MINUTO)
        de = pide * ((vence_el(contrato) - toma.de) // MINUTO)
        al_ano, paga = gana / de, gana > EJECUCION.umbral_p * de
        self._nota(toma.acabada, c, "prima", al_ano=al_ano, paga=paga, **datos)
        return contrato if paga else ""

    def _de_la_pareja(self, c: Cuenta, moneda: str, toma: Toma) -> None:
        """What a toma lets it do with a coin: first what is left of a pair, and then another."""
        if moneda in c.sin_cubrir:
            self._tras_vencer(c, moneda, toma)
        dia, plan = toma.de.date(), self._planes[c.nombre][moneda]
        if toma.de == a_las(dia, 1) and self._toca_abrir(c, moneda, dia):
            plan.probado = dia
            self._abre(c, moneda, toma, plan)
        pareja = c.parejas.get(moneda)
        if toma.de >= a_las(FINAL, 1) and pareja is not None and pareja.contrato in c.futuros:
            self._cierra(c, moneda, toma, pareja.contrato)

    def _toca_abrir(self, c: Cuenta, moneda: str, dia: date) -> bool:
        """The forced pair, whatever it pays; that of the portfolio, if it was decided today."""
        if dia >= CARTERA.sin_parejas_desde or not c.libre(moneda):
            return False
        abre = self._planes[c.nombre][moneda].abre
        return c is self.testigo or (abre is not None and abre[0] == dia)

    def _abre(self, c: Cuenta, moneda: str, toma: Toma, plan: Plan) -> None:
        dia = toma.de.date()
        contrato = plan.abre[1] if plan.abre else self._trimestral(toma, moneda)
        capital = self._capital(c, dia, toma.empezada)
        if capital is None:
            self._nota(toma.acabada, c, "sin capital", moneda=moneda)
            return
        libros = self._los_dos(toma, moneda, contrato) if contrato else None
        self.juicio.ve(
            c.nombre, "ejecucion P", dia, 2 * EJECUCION.parte_p * capital, se_ve=libros is not None
        )
        if libros is None or not self._pon(c, "abre", moneda, contrato, libros, capital):
            self._nota(toma.acabada, c, "no se abre", moneda=moneda, contrato=contrato,
                       libros=libros is not None)  # fmt: skip

    def _no_se_pudo_abrir(self, c: Cuenta) -> None:
        """The hour of opening ends and its toma did not come: what was due could not be looked
        at."""
        dia = self.hora.date()
        for moneda in MONEDAS:
            plan = self._planes[c.nombre][moneda]
            if self._toca_abrir(c, moneda, dia) and plan.probado != dia:
                capital = self._capital(c, dia, self.hora) or CERO
                self.juicio.ve(
                    c.nombre, "ejecucion P", dia, 2 * EJECUCION.parte_p * capital, se_ve=False
                )

    def _pon(
        self, c: Cuenta, que: str, moneda: str, contrato: str, libros: tuple[Libro, Libro],
        capital: Decimal,
    ) -> bool:  # fmt: skip
        """A pair, whole or nothing, with the coins that 45 % of the capital buys now."""
        q = self._cuantas(capital, libros[0], contrato)
        if not q:
            return False
        t = self._t(c, max(x.recibido for x in libros))
        hace = c.abre_pareja if que == "abre" else c.encadena
        return hace(t, moneda, contrato, q, *libros)

    def _tras_vencer(self, c: Cuenta, moneda: str, toma: Toma) -> None:
        """The coins of a pair without its future: with the next one, if it was so decided, or
        sold."""
        plan, pareja, dia = self._planes[c.nombre][moneda], c.parejas[moneda], toma.de.date()
        if pareja.entrega is not None:
            pasa = toma.de - vence_el(pareja.contrato)
            if pasa < LIQUIDA:
                return
            if plan.encadena:
                contrato = plan.encadena
                if contrato == SIEMPRE:
                    contrato = self._trimestral(toma, moneda)
                libros = (
                    self._los_dos(toma, moneda, contrato) if contrato and pasa <= HORA else None
                )
                if libros is None and pasa < HORA:
                    return  # at 09:00 again, and that is the last time
                plan.encadena = ""
                capital = self._capital(c, dia, toma.empezada)
                self.juicio.ve(
                    c.nombre, "ejecucion P", dia, EJECUCION.parte_p * (capital or CERO),
                    se_ve=libros is not None,
                )  # fmt: skip
                if (
                    libros is not None
                    and capital is not None
                    and self._pon(c, "encadena", moneda, contrato, libros, capital)
                ):
                    return
                self._nota(toma.acabada, c, "no se encadena", moneda=moneda, contrato=contrato,
                           libros=libros is not None)  # fmt: skip
        contado = toma.contado(moneda)
        if contado is not None:
            tenia = c.bolsas["centro"].monedas[moneda]
            c.vende_monedas(self._t(c, contado.recibido), moneda, contado)
            vendidas = tenia - c.bolsas["centro"].monedas[moneda]
            self.juicio.ve(
                c.nombre, "ejecucion P", dia, vendidas * contado.medio, se_ve=True
            )  # fmt: skip

    def _cierra(self, c: Cuenta, moneda: str, toma: Toma, contrato: str) -> None:
        """The last Monday at 01:00, or the first toma after it in which both legs can be."""
        libros = self._los_dos(toma, moneda, contrato, abre=False)
        if libros is None:
            return
        q = -c.futuros[contrato].neta
        if c.cierra_pareja(self._t(c, max(x.recibido for x in libros)), moneda, *libros):
            self.juicio.ve(c.nombre, "ejecucion P", toma.de.date(),
                           q * (libros[0].medio + libros[1].medio), se_ve=True)  # fmt: skip

    def _vencen(self, c: Cuenta) -> None:
        for moneda in MONEDAS:
            pareja = c.parejas.get(moneda)
            if (
                pareja is None
                or pareja.contrato not in c.futuros
                or vence_el(pareja.contrato) > self.hora
            ):
                continue
            contrato = pareja.contrato
            estimada = self._entrega(c, moneda, contrato)
            oficial = self.declarado.entregas.get(contrato)
            usada = estimada
            if oficial is not None:
                usada = Entrega(oficial, oficial, oficial, cubierta=True, oficial=True)
            c.vence(self.hora, moneda, usada)
            self.entregas.append((c.nombre, contrato, estimada, usada))
            self.juicio.ve(
                c.nombre, "vencimiento", self.hora.date(), UNO, se_ve=usada.cubierta
            )  # fmt: skip
            self.juicio.vueltas[c.nombre] += 1
            if c is self.testigo and self.hora.date() < CARTERA.sin_parejas_desde:
                self._planes[c.nombre][moneda].encadena = SIEMPRE

    def _entrega(self, c: Cuenta, moneda: str, contrato: str) -> Entrega:
        """Between the mean of the thirty lowest and that of the thirty highest of the index. If one
        of the minutes is missing, it is in the middle of what there is, and it has no bound."""
        dia = vence_el(contrato).date()
        suyos = self.minutos(dia)[moneda]
        hay = [x for i in range(30) if (x := suyos.get(a_las(dia, 7, 30 + i))) is not None]
        if not hay:
            return Entrega(*[c.marcas[contrato]] * 3, cubierta=False)
        menor, mayor = (sum((x[i] for x in hay), CERO) / len(hay) for i in (0, 1))
        return Entrega((menor + mayor) / 2, menor, mayor, cubierta=len(hay) == 30)

    # What it is worth, and what the stops say.

    def _valora(
        self, c: Cuenta, toma: Toma, marcas: Mapping[str, Decimal],
        indices: Mapping[str, Decimal], *, en_punto: bool,
    ) -> list[Mirada]:  # fmt: skip
        contado = {m: toma.contado(m) for m in MONEDAS}
        futuros = {s: toma.libro(s) for s in c.futuros if s.startswith("FF_")}
        t = self._t(c, toma.acabada)
        v = c.valora(t, marcas, indices, contado, futuros, en_punto=en_punto)
        if en_punto:
            self._ve_la_hora(c, v)
            suyos = self._valores[c.nombre]
            if v.valor is not None:
                suyos[toma.de] = (t, v.valor.centro)
            for hora in [h for h in suyos if h < toma.de - DIA]:
                del suyos[hora]
        miradas = []
        if c is self.cartera and v.valor is not None:
            if en_punto:
                m, x = self._mayor, v.valor
                self._mayor = Entre(
                    max(m.centro, x.centro), max(m.menor, x.menor), max(m.mayor, x.mayor)
                )
            miradas.append(juicio.por_valor(t, v.valor, self._mayor, acotan=c.acotan))
        if v.garantia is not None:
            miradas.append(
                juicio.por_garantia(
                    t, v.garantia, v.mantener, testigo=c is self.testigo, acotan=c.acotan
                )
            )
        return miradas

    def _ve_la_hora(self, c: Cuenta, v: Valoracion | None) -> None:
        """Once for each hour: in its toma, or when it ends without one."""
        if c.nombre in self._miradas:
            return
        self._miradas.add(c.nombre)
        algo, futuros = self._abierto[c.nombre]
        for que, hay, dice in (
            ("valor", algo or not c.vacia, v and v.valor),
            ("garantia", futuros or bool(c.futuros), v and v.garantia),
        ):
            if hay:
                self.juicio.ve(c.nombre, que, self.hora.date(), UNO, se_ve=dice is not None)
            else:
                self.juicio.nada_que_ver(c.nombre, que)

    def _acaba_el_dia(self, dia: date) -> None:
        if self._visto != dia and dia < FINAL:
            self.juicio.ve("cartera", "decision", dia, UNO, se_ve=False)

    def _balance(self, c: Cuenta, hasta: datetime) -> Balance:
        return Balance(
            hasta, c.entre(lambda b: b.valor), c.exceso, c.k(hasta), c.demora(self.aperturas),
            c.acotan,
        )  # fmt: skip

    def _revisa_si_toca(self) -> None:
        """After the toma of 00:00 of its day, or before anything else if it did not come."""
        if self._por_revisar and self.hora == a_las(self._por_revisar[0]) and not self.acabado:
            self._revisa(self._por_revisar.pop(0))

    def _revisa(self, dia: date) -> None:
        """The stops that are only looked at on these days, with all there is since the start."""
        c, w = self.cartera, self.testigo
        ahora = {
            x.nombre: self.finales.get(x.nombre) or self._balance(x, self.hora) for x in (c, w)
        }
        suyo, t = ahora["cartera"], self.hora
        # The opening of a day may have come after the account was closed.
        suyo = Balance(suyo.hasta, suyo.valor, suyo.exceso, suyo.k, c.demora(self.aperturas),
                       suyo.acotan)  # fmt: skip
        todas = [*c.operaciones, *w.operaciones]
        miradas = [
            *(
                juicio.por_lo_hecho(t, p, cifras[1], cifras[2], acotan=c.acotan)
                for p, cifras in self.juicio.dinero.items()
            ),
            juicio.por_coste(t, "perpetuo", c.operaciones, acotan=c.acotan),
            *(
                juicio.por_coste(t, mercado, todas, acotan=c.acotan and w.acotan)
                for mercado in ("futuro", "contado")
            ),
            juicio.por_exceso(t, suyo.exceso, suyo.k, acotan=c.acotan and not c.sin_cota),
        ]
        self.juicio.mira(miradas)
        self.revisiones.append(
            Revision(dia, suyo, ahora["testigo"], tuple(x for x in miradas if x is not None))
        )
        if self.juicio.sin_valor(len(self.revisiones)):
            self.juicio.cortado = "dos trimestres sin saber lo que valía la cartera"

    def concluye(self) -> dict[str, juicio.Resultado] | None:
        """What it says at the end; None while it goes on."""
        if not self.acabado:
            return None
        c, con_demora = self.cartera, None
        if self.revisiones and self.revisiones[-1].dia == FINAL:
            b = self.revisiones[-1].cartera
            if b.demora is not None:
                con_demora = juicio.por_exceso(
                    b.hasta, b.exceso + b.demora, b.k, que="el exceso de coste con la demora",
                    acotan=c.acotan and not c.sin_cota,
                )  # fmt: skip
        piezas = {x.pieza for x in c.operaciones}
        ha_operado = {
            "A": "A" in piezas,
            "C": "C" in piezas,
            "P": any(self.juicio.vueltas.values()),
        }
        return juicio.concluye(self.juicio, ha_operado, con_demora)


def minutos_de(
    carpeta: Path, hasta: datetime | None
) -> Callable[[date], Mapping[str, Mapping[datetime, tuple[Decimal, Decimal]]]]:
    """The minutes of the index of a day of expiry: of each one, what the first toma that brings it
    says. They are asked for until the next morning."""

    @functools.cache
    def del_dia(dia: date) -> Mapping[str, Mapping[datetime, tuple[Decimal, Decimal]]]:
        salida: dict[str, dict[datetime, tuple[Decimal, Decimal]]] = {m: {} for m in MONEDAS}
        fin = a_las(dia + DIA, VENCE) + LIQUIDA
        for toma in tomas(carpeta, ("horaria",), a_las(dia, VENCE), min(fin, hasta or fin)):
            for moneda, suyos in salida.items():
                for minuto, vela in toma.minutos(moneda).items():
                    suyos.setdefault(minuto, vela)
        return salida

    return del_dia
