"""The account of the portfolio (``02`` §12.9.6), event by event: what it has, what it owes and what
each thing has cost. It reads nothing and decides nothing: who follows the tomas says what happened,
in order.

**Three purses at once.** That of the centre, which is the one that is judged; and the two of
outside, with the delivery of each quarterly future at the end that leaves less money and at the one
that leaves more. What is done is the same in the three, but for the coins that are left after an
expiry: each one sells or keeps its own. Whatever the real deliveries were inside their intervals,
the account is between those two (SOMB-06 to SOMB-08).

**Until they stop being the same account.** If the exchange or the book could have said one thing to
one of them and another to another, or if a delivery has no bound, the two of outside are dropped.
From then on there is only the centre, and what needed a bound is in doubt (SOMB-05, SOMB-09)."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta
from decimal import Context, Decimal
from typing import Any, Final

from kbot.core.clock import to_rfc3339
from kbot.sombra.reglas import CARTERA
from kbot.sombra.toma import Libro

# Every sum of the account is made with these digits: the same tomas give the same bytes.
CONTEXTO: Final = Context(prec=50)
CERO: Final = Decimal(0)
HORA: Final = timedelta(hours=1)
MICRO: Final = timedelta(microseconds=1)
HORAS_DEL_ANO: Final = Decimal(8760)
MONEDAS: Final = ("XBT", "ETH")  # in the order in which they are converted
BOLSAS: Final = ("centro", "baja", "alta")

EJECUCION: Final = CARTERA.ejecucion
CUENTA: Final = CARTERA.cuenta
ESTUDIO: Final = CARTERA.estudio


@dataclass(frozen=True)
class Entre:
    """A figure, and the least and the most it can be with any deliveries."""

    centro: Decimal = CERO
    menor: Decimal = CERO
    mayor: Decimal = CERO

    def __add__(self, otra: Entre) -> Entre:
        return Entre(
            self.centro + otra.centro, self.menor + otra.menor, self.mayor + otra.mayor
        )  # fmt: skip

    def __sub__(self, otra: Entre) -> Entre:
        return Entre(
            self.centro - otra.centro, self.menor - otra.mayor, self.mayor - otra.menor
        )  # fmt: skip

    def por(self, divisor: Entre) -> Entre | None:
        """The quotient, or None if what divides may not be above zero."""
        if divisor.menor <= 0 or divisor.centro <= 0:
            return None
        return Entre(
            self.centro / divisor.centro,
            self.menor / (divisor.mayor if self.menor > 0 else divisor.menor),
            self.mayor / (divisor.menor if self.mayor > 0 else divisor.mayor),
        )


def fija(x: Decimal) -> Entre:
    return Entre(x, x, x)


def entre(cifras: Mapping[str, Decimal]) -> Entre:
    """Of one figure for each purse."""
    fuera = [x for bolsa, x in cifras.items() if bolsa != "centro"] or [cifras["centro"]]
    return Entre(cifras["centro"], min(fuera), max(fuera))


def suma(cifras: Iterable[Entre]) -> Entre:
    return sum(cifras, Entre())


@dataclass(frozen=True)
class Entrega:
    """What a future is settled at. Without the thirty minutes or the official figure it has no
    bound, whatever the three numbers say."""

    centro: Decimal
    menor: Decimal
    mayor: Decimal
    cubierta: bool
    oficial: bool = False

    def de(self, bolsa: str) -> Decimal:
        """The futures are sold: the highest price is the one that leaves less money."""
        return {"centro": self.centro, "baja": self.mayor, "alta": self.menor}[bolsa]


def recorre(
    lado: Iterable[Sequence[Decimal]], cantidad: Decimal, medio: Decimal | None
) -> tuple[Decimal, Decimal]:
    """How much of ``cantidad`` there is from the best price on, and its money. With ``medio``,
    nothing that is further from it than the limit. What is done whole is ``cantidad`` itself, and
    not a sum that may have lost its last digit: of what is sold whole, nothing is left."""
    hecho, dinero = CERO, CERO
    for precio, hay in lado:
        falta = cantidad - hecho
        if falta <= 0 or (medio is not None and abs(precio - medio) > EJECUCION.limite * medio):
            break
        if falta <= hay:
            return cantidad, dinero + falta * precio
        hecho += hay
        dinero += hay * precio
    return hecho, dinero


def cabe(libro: Libro, cantidad: Decimal) -> bool:
    """Whether an order, a purchase or a sale if it is below zero, is done whole."""
    lado = libro.ventas if cantidad > 0 else libro.compras
    return recorre(lado, abs(cantidad), libro.medio)[0] == abs(cantidad)


def todo(libro: Libro | None, tiene: Decimal) -> Decimal | None:
    """The money of closing what is held, as far as the book goes: it is to value it, and not an
    order. None if there is not enough."""
    if not tiene:
        return CERO
    lado = () if libro is None else libro.compras if tiene > 0 else libro.ventas
    hecho, dinero = recorre(lado, abs(tiene), None)
    return dinero if hecho == abs(tiene) else None


class Oferta:
    """The book of a contract in a toma. What an order takes, the next one does not find."""

    def __init__(self, libro: Libro):
        self.libro, self.medio = libro, libro.medio
        self._ventas = [list(x) for x in libro.ventas]
        self._compras = [list(x) for x in libro.compras]

    def pide(self, cantidad: Decimal) -> tuple[Decimal, Decimal]:
        """What is done of an order, with its sign, and its money."""
        hecho, dinero = recorre(self._lado(cantidad), abs(cantidad), self.medio)
        return (hecho if cantidad > 0 else -hecho), dinero

    def quita(self, cantidad: Decimal) -> None:
        falta = abs(cantidad)
        for tramo in self._lado(cantidad):
            n = min(falta, tramo[1])
            tramo[1] -= n
            falta -= n

    def _lado(self, cantidad: Decimal) -> list[list[Decimal]]:
        return self._ventas if cantidad > 0 else self._compras


@dataclass(frozen=True)
class Coste:
    """Of an execution: its money at the middle of its book and the one that was paid, the fee, and
    what the study would have charged for it."""

    a_medio: Entre
    pagado: Entre
    distancia: Entre
    comision: Entre
    estudio: Entre

    @property
    def exceso(self) -> Entre:
        return self.distancia + self.comision - self.estudio

    @classmethod
    def de(
        cls, q: Decimal, dinero: Decimal, medio: Decimal, tanto: Decimal, estudio: Decimal
    ) -> Coste:
        a_medio = abs(q) * medio
        cifras = (a_medio, dinero, abs(dinero - a_medio), dinero * tanto, a_medio * estudio)
        return cls(*map(fija, cifras))

    @classmethod
    def entre(cls, cuantos: Mapping[str, Coste], *, cruzan: bool) -> Coste:
        """Of the three purses. All of it grows with what is traded, and so it is between those of
        the two of outside; if one of them buys and the other one sells, from nothing on."""
        cifras = []
        for campo in fields(cls):
            x = entre({bolsa: getattr(c, campo.name).centro for bolsa, c in cuantos.items()})
            cifras.append(Entre(x.centro, CERO, x.mayor) if cruzan else x)
        return cls(*cifras)


def se_cruzan(cambian: Mapping[str, Decimal]) -> bool:
    """One buys and another one sells: in between there are orders as small as one likes."""
    return min(cambian.values()) < 0 < max(cambian.values())


def moneda_de(contrato: str) -> str:
    return contrato.split("_")[1].removesuffix("USD")


@dataclass
class Bolsa:
    usd: Decimal
    monedas: dict[str, Decimal] = field(default_factory=lambda: dict.fromkeys(MONEDAS, CERO))
    falta: Decimal = CERO  # the most that has been missing since the hour began
    al_empezar: Decimal = CERO  # what was missing when the day began
    cargo: Decimal = CERO
    cargo_estudio: Decimal = CERO
    conversion: Decimal = CERO  # paid for it
    seca: bool = False  # after an expiry, it had no coins left to convert
    valor: Decimal = CERO  # the last one of an hour that is known
    k: Decimal = CERO  # dollars by the hours they have been there


@dataclass
class Futuro:
    """What there is of a contract: what each piece has of it, and the net position, which is the
    only one that the exchange sees."""

    piezas: dict[str, Decimal]
    entrada: Decimal
    desde: datetime  # its financing is settled up to here

    @property
    def neta(self) -> Decimal:
        return sum(self.piezas.values(), CERO)


@dataclass
class Pareja:
    """Coins held and a future sold; after it expires, only the coins, until they are sold."""

    contrato: str
    entrega: Entrega | None = None


@dataclass(frozen=True)
class Operacion:
    """What was done once."""

    t: datetime
    pieza: str
    mercado: str  # perpetuo, futuro or contado
    coste: Coste
    # The contract, its quantity, the day it was due and the middle of its book: what the delay has
    # cost is known when the opening of that day is.
    tocaba: tuple[str, Decimal, date, Decimal] | None = None


@dataclass
class DeLaHora:
    """The financing of a contract in the hour that is running."""

    pagado: Decimal = CERO
    estudio: Decimal = CERO
    dinero: Decimal = CERO  # by the hours it is held


@dataclass(frozen=True)
class Valoracion:
    """What an account is worth when it is looked at; None, if something of it was not seen."""

    t: datetime
    valor: Entre | None
    garantia: Entre | None
    mantener: Decimal


class Cuenta:
    """One account. Everything it is told comes in the order in which it happened."""

    def __init__(self, nombre: str, capital: Decimal, desde: datetime):
        self.nombre = nombre
        self.bolsas = {x: Bolsa(capital, valor=capital) for x in BOLSAS}
        self.hora = desde  # the one that is running
        self.futuros: dict[str, Futuro] = {}
        self.parejas: dict[str, Pareja] = {}
        # What is known of the market: the last of each.
        self.marcas: dict[str, Decimal] = {}
        self.indices: dict[str, Decimal] = {}
        self.niveles: dict[str, Sequence[tuple[Decimal, Decimal, Decimal]]] = {}
        self.tasas: dict[str, Decimal] = {}
        self._sabidas: set[str] = set()  # the rates that are of this hour
        self._al_empezar: dict[str, Decimal] = {}  # the marks that the hour began with
        # What is being counted.
        self.operaciones: list[Operacion] = []
        self.demoras: list[Entre] = []  # of the coins that an expiry left uncovered
        self.financiacion = CERO  # what it has cost above the study
        self.financiado = {True: CERO, False: CERO}  # money by hours, with its rate and without
        self.supuesto = CERO  # the dollars of the hours without it, whatever their sign
        self.dudas: list[tuple[datetime, str]] = []
        self.libro: list[dict[str, Any]] = []
        self._horas: dict[str, DeLaHora] = {}
        self._vencio = False
        self._toma = ""  # the last one that was looked at
        self.ultimo = desde  # when the last event was
        self._apunta(desde, "empieza", capital=capital)

    # What it has.

    @property
    def acotan(self) -> bool:
        return len(self.bolsas) > 1

    def entre(self, campo: Callable[[Bolsa], Decimal]) -> Entre:
        return entre({x: campo(b) for x, b in self.bolsas.items()})

    def tiene(self, pieza: str, contrato: str) -> Decimal:
        futuro = self.futuros.get(contrato)
        return CERO if futuro is None else futuro.piezas.get(pieza, CERO)

    def de_la_pieza(self, pieza: str) -> dict[str, Decimal]:
        return {s: q for s, f in self.futuros.items() if (q := f.piezas.get(pieza, CERO))}

    def monedas(self, moneda: str) -> Decimal:
        """Those of the purse that has more: while there are some, there is something to sell."""
        return max(self._tiene_cada_una(moneda).values())

    def _tiene_cada_una(self, moneda: str) -> dict[str, Decimal]:
        return {x: b.monedas[moneda] for x, b in self.bolsas.items()}

    def libre(self, moneda: str) -> bool:
        """Whether the account that is judged has no pair of it, nor anything left of one."""
        pareja = self.parejas.get(moneda)
        return pareja is None or (
            pareja.contrato not in self.futuros and not self.bolsas["centro"].monedas[moneda]
        )

    @property
    def sin_cubrir(self) -> list[str]:
        """The coins whose future is not there any more."""
        return [m for m, p in self.parejas.items() if p.contrato not in self.futuros]

    @property
    def vacia(self) -> bool:
        return not self.futuros and not any(map(self.monedas, MONEDAS))

    def abierto(self, *, solo_perpetuos: bool = False) -> Decimal:
        return sum(
            (
                f.neta * (self.marcas[s] - f.entrada)
                for s, f in self.futuros.items()
                if s.startswith("PF_") or not solo_perpetuos
            ),
            CERO,
        )

    def _garantia(self, bolsa: Bolsa) -> Decimal:
        monedas = sum((q * self.indices[m] for m, q in bolsa.monedas.items() if q), CERO)
        return bolsa.usd + self.abierto() + CUENTA.monedas_en_garantia * monedas

    def exigen(self, *, para_abrir: bool) -> Decimal:
        """What the positions ask for, with the table of each contract. Of one coin, if some are
        bought and others are sold, the bigger side."""
        lados: dict[str, list[Decimal]] = {}
        for s, f in self.futuros.items():
            dinero = abs(f.neta) * self.marcas[s]
            abrir, mantener = CUENTA.garantia_sin_tabla
            for desde, uno, otro in self.niveles.get(s, ()):
                if dinero >= desde:
                    abrir, mantener = uno, otro
            lado = lados.setdefault(moneda_de(s), [CERO, CERO])
            lado[f.neta < 0] += dinero * (abrir if para_abrir else mantener)
        return sum((max(x) for x in lados.values()), CERO)

    # What is known of the market.

    def sabe(
        self, toma: str, marcas: Mapping[str, Decimal], indices: Mapping[str, Decimal]
    ) -> None:
        """The prices of a toma. Between two of them, the last ones are the ones that count."""
        self._toma = toma
        self.marcas.update(marcas)
        self.indices.update(indices)
        self._mira_lo_que_falta()

    def empieza_la_hora(self, tasas: Mapping[str, Decimal]) -> None:
        """What the toma of its beginning says: the rates of this hour, and its marks."""
        self.tasas.update(tasas)
        self._sabidas = set(tasas)
        self._al_empezar = dict(self.marcas)

    # What happens by itself.

    def acaba_la_hora(self) -> None:
        """The financing of each perpetual, first those that pay, and then the charge."""
        fin = self.hora + HORA
        flujos = [(self._devenga(s, fin), s) for s in sorted(self.futuros) if s.startswith("PF_")]
        for flujo, _ in sorted(flujos, key=lambda x: (x[0] >= 0, x[1])):
            self._cobra(flujo)
        for s, de in sorted(self._horas.items()):
            sabida, exceso = s in self._sabidas, de.pagado - de.estudio
            # What is supposed cannot make it cheaper.
            self.financiacion += exceso if sabida else max(exceso, CERO)
            self.financiado[sabida] += de.dinero
            self.supuesto += CERO if sabida else abs(de.pagado)
        cargos = {}
        for nombre, b in self.bolsas.items():
            cargos[nombre] = CUENTA.cargo_hora * b.falta
            b.cargo += cargos[nombre]
            b.usd -= cargos[nombre]
            self._convierte(b)
            b.falta = self._le_falta(b)
            b.k += b.valor
            if fin.hour == 0:
                b.cargo_estudio += 24 * CUENTA.cargo_hora * (b.al_empezar + b.falta) / 2
                b.al_empezar = b.falta
        self.hora, self._horas, self._sabidas = fin, {}, set()
        self._al_empezar = dict(self.marcas)
        self._apunta(fin, "hora", financiacion=sum((x for x, _ in flujos), CERO), cargo=cargos)

    def vence(self, t: datetime, moneda: str, entrega: Entrega) -> None:
        """The future is settled, and the coins are left uncovered."""
        pareja = self.parejas[moneda]
        if not entrega.cubierta:
            self._duda(t, f"{pareja.contrato}: su entrega no tiene cota")
        futuro = self.futuros.pop(pareja.contrato)
        q = futuro.neta
        for nombre, b in self.bolsas.items():
            precio = entrega.de(nombre)
            b.usd += q * (precio - futuro.entrada) - abs(q) * precio * EJECUCION.comision_futuros
        pareja.entrega, self._vencio = entrega, True
        self._tras_un_suceso()
        self._apunta(
            t, "vence", moneda=moneda, contrato=pareja.contrato, cantidad=q,
            entrega=[entrega.centro, entrega.menor, entrega.mayor],
            cubierta=entrega.cubierta, oficial=entrega.oficial,
        )  # fmt: skip

    def retira(self, t: datetime, contrato: str) -> None:
        """One that Kraken does not list any more: closed at the last mark, with a punishment for
        what each piece had of it, as in the study."""
        futuro, marca = self.futuros[contrato], self.marcas[contrato]
        devengado = self._devenga(contrato, t) if contrato.startswith("PF_") else CERO
        tenian = sum((abs(q) for q in futuro.piezas.values()), CERO)
        castigo = CUENTA.castigo_retirado * tenian * marca
        del self.futuros[contrato]
        self._cobra(devengado + futuro.neta * (marca - futuro.entrada) - castigo)
        self._apunta(t, "retira", contrato=contrato, marca=marca, castigo=castigo,
                     financiacion=devengado)  # fmt: skip

    def retira_monedas(self, t: datetime, moneda: str) -> None:
        """Coins that could not be sold by the last day, at the index and with the same one."""
        precio = self.indices[moneda] * (1 - CUENTA.castigo_retirado)
        for b in self.bolsas.values():
            b.usd += b.monedas[moneda] * precio
            b.monedas[moneda] = CERO
        self.parejas.pop(moneda, None)
        self._tras_un_suceso()
        self._apunta(t, "retira_monedas", moneda=moneda, indice=self.indices[moneda])

    # What is done.

    def opera(
        self, t: datetime, pieza: str, contrato: str, oferta: Oferta, pide: Decimal, tocaba: date,
        decidido: Decimal,
    ) -> Decimal:  # fmt: skip
        """An order of A or of C, as far as there is an offer for it. Returns what is done. What
        adds to the net position is only done if the guarantees reach afterwards; what only
        reduces it, always. ``decidido`` is the position that is due, before it is rounded."""
        hecho, dinero = oferta.pide(pide)
        neta = self.futuros[contrato].neta if contrato in self.futuros else CERO
        solo_reduce = neta * hecho < 0 and abs(hecho) <= abs(neta)

        def hace() -> tuple[dict[str, Any], dict[str, bool]]:
            apunte = self._negocia(t, pieza, contrato, hecho, dinero, oferta.medio)
            return apunte, self._llegan(siempre=solo_reduce)

        suyo = {
            "pieza": pieza, "contrato": contrato, "tocaba": tocaba, "decidido": decidido,
            "pide": pide, "pedido": oferta.libro.pedido, "recibido": oferta.libro.recibido,
            "medio": oferta.medio,
        }  # fmt: skip
        porque = f"{contrato}: la garantía no llega en todas las cuentas"
        apunte = self._si_pueden(t, hace, porque) if hecho else None
        if apunte is None:
            self._apunta(t, "rechaza", accion="orden", **suyo)
            return CERO
        oferta.quita(hecho)
        coste = Coste.de(hecho, dinero, oferta.medio, EJECUCION.comision_futuros, ESTUDIO.perpetuo)
        suya = (contrato, hecho, tocaba, oferta.medio)
        self.operaciones.append(Operacion(t, pieza, "perpetuo", coste, suya))
        self._apunta(t, "orden", **suyo, coste=coste, **apunte)
        return hecho

    def abre_pareja(
        self, t: datetime, moneda: str, contrato: str, q: Decimal, contado: Libro, futuro: Libro
    ) -> bool:
        """The coins first and then the future: whole, or nothing."""
        if self.monedas(moneda):
            self._duda(t, f"{moneda}: a una cuenta de fuera le quedan monedas de la anterior")
        return self._pon(t, "abre", moneda, contrato, q, contado, futuro)

    def encadena(
        self, t: datetime, moneda: str, contrato: str, q: Decimal, contado: Libro, futuro: Libro
    ) -> bool:
        """After an expiry, the coins are left in ``q`` and that many of the next future are sold:
        both, or nothing. What one purse buys, another one may have to sell."""
        return self._pon(t, "encadena", moneda, contrato, q, contado, futuro)

    def _pon(
        self, t: datetime, que: str, moneda: str, contrato: str, q: Decimal, contado: Libro,
        futuro: Libro,
    ) -> bool:  # fmt: skip
        suyo = {"moneda": moneda, "contrato": contrato, "cantidad": q}
        suyo |= self._de_los_libros(contado, futuro)
        anterior, tenian = self.parejas.get(moneda), self._tiene_cada_una(moneda)
        # What one purse buys, another one may have to sell.
        faltan = {x: q - tiene for x, tiene in tenian.items()}
        puesta = None
        if cabe(futuro, -q) and self._contesta(t, contado, faltan):
            tanto = self._comision_contado(t)
            _, cobran = recorre(futuro.compras, q, futuro.medio)

            def hace() -> tuple[Any, dict[str, bool]]:
                cambian = {x: faltan[x] for x in self.bolsas}
                coste = self._cambia_monedas(moneda, cambian, contado, tanto)
                # With dollars that it already has: no coins are converted to buy coins.
                pagan = {x: b.usd >= 0 or faltan[x] <= 0 for x, b in self.bolsas.items()}
                self._tras_un_suceso()
                apunte = self._negocia(t, "P", contrato, -q, cobran, futuro.medio)
                llegan = self._llegan()
                return (cambian, coste, apunte), {x: pagan[x] and llegan[x] for x in llegan}

            porque = f"{moneda}: no todas las cuentas podrían dejar sus monedas en {q}"
            puesta = self._si_pueden(t, hace, porque, cruzan=se_cruzan(faltan))
        if puesta is None:
            self._apunta(t, "rechaza", accion=que, **suyo)
            return False
        cambian, coste, apunte = puesta
        self._del_contado(t, coste)
        if anterior is not None and anterior.entrega is not None:
            tenian = {x: tenian[x] for x in self.bolsas}
            self._ha_tardado(tenian, anterior.entrega, contado.medio)
        self.parejas[moneda] = Pareja(contrato)
        vendido = self._del_futuro(t, q, cobran, futuro)
        self._apunta(
            t, que, **suyo, cambia=cambian, tanto=tanto, contado=coste, futuro=vendido, **apunte
        )
        return True

    def vende_monedas(self, t: datetime, moneda: str, contado: Libro) -> None:
        """Those that an expiry left, as far as there is an offer. It asks nobody for leave."""
        pareja = self.parejas[moneda]
        venden = {
            x: recorre(contado.compras, tiene, contado.medio)[0]
            for x, tiene in self._tiene_cada_una(moneda).items()
        }
        if any(venden.values()):
            # Not before: who sells nothing pays no fee, and not knowing it may leave the centre
            # alone.
            tanto = self._comision_contado(t)
            cambian = {x: -venden[x] for x in self.bolsas}
            coste = self._cambia_monedas(moneda, cambian, contado, tanto)
            self._del_contado(t, coste)
            if pareja.entrega is not None:
                vendidas = {x: -q for x, q in cambian.items()}
                self._ha_tardado(vendidas, pareja.entrega, contado.medio)
            self._tras_un_suceso()
            self._apunta(t, "vende", moneda=moneda, cambia=cambian, tanto=tanto, contado=coste,
                         **self._de_los_libros(contado))  # fmt: skip
        if not self.monedas(moneda):
            del self.parejas[moneda]

    def cierra_pareja(self, t: datetime, moneda: str, contado: Libro, futuro: Libro) -> bool:
        """Before it expires, on the last day: the coins sold and the future bought back, both or
        nothing."""
        contrato = self.parejas[moneda].contrato
        q = -self.futuros[contrato].neta
        suyo = {"moneda": moneda, "contrato": contrato, "cantidad": q}
        suyo |= self._de_los_libros(contado, futuro)
        venden = {x: -tiene for x, tiene in self._tiene_cada_una(moneda).items()}
        if not cabe(futuro, q) or not self._contesta(t, contado, venden):
            self._apunta(t, "rechaza", accion="cierra", **suyo)
            return False
        tanto = self._comision_contado(t)
        cambian = {x: venden[x] for x in self.bolsas}
        coste = self._cambia_monedas(moneda, cambian, contado, tanto)
        self._del_contado(t, coste)
        self._tras_un_suceso()
        _, pagan = recorre(futuro.ventas, q, futuro.medio)
        apunte = self._negocia(t, "P", contrato, q, pagan, futuro.medio)
        del self.parejas[moneda]
        comprado = self._del_futuro(t, q, pagan, futuro)
        self._apunta(t, "cierra", **suyo, cambia=cambian, tanto=tanto, contado=coste,
                     futuro=comprado, **apunte)  # fmt: skip
        return True

    def valora(
        self,
        t: datetime,
        marcas: Mapping[str, Decimal],
        indices: Mapping[str, Decimal],
        contado: Mapping[str, Libro | None],
        futuros: Mapping[str, Libro | None],
        *,
        en_punto: bool,
    ) -> Valoracion:
        """What it is worth with what a toma says, and nothing that is remembered. The two books of
        a pair are walked as far as it takes: it is not an order. Only the value of a toma that is
        of an hour is the capital of that hour."""
        sueltos = self._quedaria(t, contado, futuros)
        valor = None
        if (
            sueltos is not None
            and {s for s in self.futuros if s.startswith("PF_")} <= marcas.keys()
        ):
            abierto = self.abierto(solo_perpetuos=True)
            cada = {x: b.usd + abierto + sueltos[x] for x, b in self.bolsas.items()}
            valor = entre(cada)
            if en_punto:
                for x, b in self.bolsas.items():
                    b.valor = cada[x]
        saben = {
            x: all(m in indices for m, q in b.monedas.items() if q) for x, b in self.bolsas.items()
        }
        if len(set(saben.values())) > 1:
            self._duda(t, "falta el índice de unas monedas que no todas tienen")
        garantia = None
        if self.futuros.keys() <= marcas.keys() and saben["centro"]:
            garantia = self.entre(self._garantia)
        mantener = self.exigen(para_abrir=False)
        self._apunta(t, "valora", en_punto=en_punto, valor=valor, garantia=garantia,
                     mantener=mantener)  # fmt: skip
        return Valoracion(t, valor, garantia, mantener)

    # What it has cost (§12.9.8).

    def k(self, hasta: datetime) -> Entre:
        """The capital by the time it has been there, in years: the hours that have ended, and of
        the one that is running, its part."""
        parte = Decimal((hasta - self.hora) // MICRO) / (HORA // MICRO)
        return self.entre(lambda b: (b.k + b.valor * parte) / HORAS_DEL_ANO)

    @property
    def partidas(self) -> dict[str, Entre]:
        """What there is above what the study counted for the same, by its cause."""
        return {
            "ejecucion": suma(x.coste.exceso for x in self.operaciones),
            # A payment that is received does not cover a dear execution.
            "financiacion": fija(max(self.financiacion, CERO)),
            "cargo": self.entre(lambda b: b.cargo) - self.entre(lambda b: b.cargo_estudio),
            "conversiones": self.entre(lambda b: b.conversion),
        }

    @property
    def exceso(self) -> Entre:
        """S, the sum of them."""
        return suma(self.partidas.values())

    @property
    def sin_cota(self) -> bool:
        """The lowest one had nothing left to convert: what it would have paid is not bounded."""
        return any(b.seca for b in self.bolsas.values())

    def demora(self, aperturas: Mapping[tuple[str, date], Decimal]) -> Entre | None:
        """D, or None if the opening of a day was never seen."""
        total = suma(self.demoras)
        for x in self.operaciones:
            if x.tocaba is not None:
                contrato, q, dia, medio = x.tocaba
                if (contrato, dia) not in aperturas:
                    return None
                total += fija(q * (medio - aperturas[contrato, dia]))
        return total

    # By inside.

    def _duda(self, t: datetime, porque: str) -> None:
        """The three are not the same account any more: that of the centre goes on by itself."""
        if self.acotan:
            self.dudas.append((t, porque))
            self.bolsas = {"centro": self.bolsas["centro"]}
            self._apunta(t, "duda", porque=porque)

    def _le_falta(self, b: Bolsa) -> Decimal:
        return max(CERO, -(b.usd + self.abierto()))

    def _mira_lo_que_falta(self) -> None:
        for b in self.bolsas.values():
            b.falta = max(b.falta, self._le_falta(b))

    def _tras_un_suceso(self) -> None:
        for b in self.bolsas.values():
            self._convierte(b)
        self._mira_lo_que_falta()

    def _cobra(self, flujo: Decimal) -> None:
        for b in self.bolsas.values():
            b.usd += flujo
        self._tras_un_suceso()

    def _convierte(self, b: Bolsa) -> None:
        """Dollars below zero are made up for with coins, no more than it takes."""
        for m in MONEDAS:
            if b.usd < 0 and b.monedas[m]:
                todas = b.monedas[m] * self.indices[m]
                queda = 1 - CUENTA.conversion
                if todas * queda <= -b.usd:
                    b.usd += todas * queda
                    b.conversion += todas * CUENTA.conversion
                    b.monedas[m] = CERO
                else:
                    vendidas = -b.usd / queda
                    b.conversion += vendidas * CUENTA.conversion
                    b.monedas[m] -= vendidas / self.indices[m]
                    b.usd = CERO
        b.seca = b.seca or (self._vencio and b.usd < 0)

    def _devenga(self, contrato: str, hasta: datetime) -> Decimal:
        """What a perpetual is paid (or pays, below zero) since it was settled."""
        f, de = self.futuros[contrato], self._horas.setdefault(contrato, DeLaHora())
        parte = Decimal((hasta - f.desde) // MICRO) / (HORA // MICRO)
        f.desde = hasta
        marca = self._al_empezar.get(contrato, self.marcas[contrato])
        pagado = f.neta * self.tasas.get(contrato, CERO) * parte
        compradas = sum((max(q, CERO) for q in f.piezas.values()), CERO)
        de.pagado += pagado
        de.estudio += compradas * marca * parte * ESTUDIO.financiacion / HORAS_DEL_ANO
        de.dinero += abs(f.neta) * marca * parte
        return -pagado

    def _negocia(
        self, t: datetime, pieza: str, contrato: str, q: Decimal, dinero: Decimal, medio: Decimal
    ) -> dict[str, Any]:
        """An execution of a future: what it had accrued, what it realises and its fee, together."""
        f = self.futuros.get(contrato)
        if f is None:
            self.marcas.setdefault(contrato, medio)
            f = self.futuros[contrato] = Futuro({}, CERO, t)
        devengado = self._devenga(contrato, t) if contrato.startswith("PF_") else CERO
        neta, realizado = f.neta, CERO
        if neta * q >= 0:
            f.entrada = (abs(neta) * f.entrada + dinero) / (abs(neta) + abs(q))
        else:
            precio, cierra = dinero / abs(q), min(abs(q), abs(neta))
            realizado = cierra * (precio - f.entrada) * (1 if neta > 0 else -1)
            if abs(q) > abs(neta):
                f.entrada = precio
        f.piezas[pieza] = f.piezas.get(pieza, CERO) + q
        if not any(f.piezas.values()):
            del self.futuros[contrato]
        comision = dinero * EJECUCION.comision_futuros
        self._cobra(devengado + realizado - comision)
        return {"hace": q, "dinero": dinero, "financiacion": devengado, "realizado": realizado,
                "comision": comision}  # fmt: skip

    def _llegan(self, *, siempre: bool = False) -> dict[str, bool]:
        """Whether the guarantees of each purse cover what is asked for to open."""
        exigen = CERO if siempre else self.exigen(para_abrir=True)
        return {x: siempre or self._garantia(b) >= exigen for x, b in self.bolsas.items()}

    def _si_pueden[T](
        self, t: datetime, hace: Callable[[], tuple[T, dict[str, bool]]], porque: str, *,
        cruzan: bool = False,
    ) -> T | None:  # fmt: skip
        """Does it, and undoes it if that of the centre could not. If not all of them would have
        been told the same, the two of outside are left first, and then it does it by itself."""
        antes = copy.deepcopy((self.bolsas, self.futuros, self._horas))
        hecho, pueden = hace()
        distinto = self._contestan_distinto(pueden, cruzan=cruzan)
        if distinto or not pueden["centro"]:
            self.bolsas, self.futuros, self._horas = antes
        if distinto:
            self._duda(t, porque)
            hecho = hace()[0] if pueden["centro"] else hecho
        return hecho if pueden["centro"] else None

    def _contestan_distinto(self, pueden: Mapping[str, bool], *, cruzan: bool) -> bool:
        """The more dollars and coins, the easier: if the lowest can, they all can; if the highest
        cannot, none can. When they cross, only the first one is an answer for all."""
        if not self.acotan:
            return False
        return not pueden["baja"] and (cruzan or pueden["alta"])

    def _contesta(self, t: datetime, contado: Libro, cambian: Mapping[str, Decimal]) -> bool:
        """Whether the order of the centre fits in the book of spot."""
        caben = {x: cabe(contado, q) for x, q in cambian.items() if x in self.bolsas}
        fuera = {caben[x] for x in caben if x != "centro"}
        if len(fuera) > 1 or (se_cruzan(cambian) and not all(fuera)):
            self._duda(t, "el libro del contado no contesta a todas lo mismo")
        return caben["centro"]

    def _comision_contado(self, t: datetime) -> Decimal:
        """The published one for what was traded in the thirty days before."""
        desde = t - timedelta(days=EJECUCION.dias_de_volumen)
        negociado = suma(
            x.coste.pagado for x in self.operaciones if x.mercado == "contado" and x.t > desde
        )
        centro, menor, mayor = (
            [tanto for nivel, tanto in EJECUCION.comision_contado if x >= nivel][-1]
            for x in (negociado.centro, negociado.menor, negociado.mayor)
        )
        if menor != mayor:
            self._duda(t, "no todas las cuentas pagarían la misma comisión del contado")
        return centro

    def _cambia_monedas(
        self, moneda: str, cambian: Mapping[str, Decimal], contado: Libro, tanto: Decimal
    ) -> Coste:
        """Each purse buys or sells its own."""
        costes = {}
        for x, q in cambian.items():
            lado = contado.ventas if q > 0 else contado.compras
            _, dinero = recorre(lado, abs(q), contado.medio)
            self.bolsas[x].usd -= (dinero if q > 0 else -dinero) + dinero * tanto
            self.bolsas[x].monedas[moneda] += q
            costes[x] = Coste.de(q, dinero, contado.medio, tanto, ESTUDIO.contado)
        return Coste.entre(costes, cruzan=se_cruzan(cambian))

    def _del_contado(self, t: datetime, coste: Coste) -> None:
        self.operaciones.append(Operacion(t, "P", "contado", coste))

    def _del_futuro(self, t: datetime, q: Decimal, dinero: Decimal, libro: Libro) -> Coste:
        coste = Coste.de(q, dinero, libro.medio, EJECUCION.comision_futuros, ESTUDIO.futuro)
        self.operaciones.append(Operacion(t, "P", "futuro", coste))
        return coste

    @staticmethod
    def _de_los_libros(*libros: Libro) -> dict[str, Any]:
        """Of each one: when it was asked for, when it came, and its middle."""
        return {
            "pedidos": [x.pedido for x in libros],
            "recibidos": [x.recibido for x in libros],
            "medios": [x.medio for x in libros],
        }

    def _ha_tardado(
        self, cantidades: Mapping[str, Decimal], entrega: Entrega, medio: Decimal
    ) -> None:
        """Coins that an expiry left uncovered, until now."""
        q = entre(cantidades)
        centro = q.centro * (entrega.centro - medio)
        esquinas = [centro]
        if self.acotan:
            esquinas = [
                a * (b - medio) for a in (q.menor, q.mayor) for b in (entrega.menor, entrega.mayor)
            ]
        self.demoras.append(Entre(centro, min(esquinas), max(esquinas)))

    def _quedaria(
        self, t: datetime, contado: Mapping[str, Libro | None],
        futuros: Mapping[str, Libro | None],
    ) -> dict[str, Decimal] | None:  # fmt: skip
        """Of the pairs, if they were closed now; None if one of their books does not say it."""
        cobran = {
            m: {x: todo(contado.get(m), b.monedas[m]) for x, b in self.bolsas.items()}
            for m in MONEDAS
        }
        if any(len({y is None for y in de_una.values()}) > 1 for de_una in cobran.values()):
            self._duda(t, "el libro del contado no llega para valorarlas a todas")
        queda = 1 - self._comision_contado(t) if any(map(self.monedas, MONEDAS)) else CERO
        salida = dict.fromkeys(self.bolsas, CERO)
        for de_una in cobran.values():
            for x in salida:
                if (dinero := de_una[x]) is None:
                    return None
                salida[x] += dinero * queda
        for s, f in self.futuros.items():
            if s.startswith("PF_"):
                continue
            paga = todo(futuros.get(s), f.neta)
            if paga is None:
                return None
            gana = -f.neta * f.entrada - paga * (1 + EJECUCION.comision_futuros)
            salida = {x: y + gana for x, y in salida.items()}
        return salida

    def _apunta(self, t: datetime, que: str, **datos: Any) -> None:
        """What happened, and what every purse was left with."""
        if t < self.ultimo or not self.hora <= t < self.hora + HORA:
            raise ValueError(f"{que} a las {to_rfc3339(t)}: no es su hora")
        self.ultimo = t
        bolsas = {x: [b.usd, *b.monedas.values()] for x, b in self.bolsas.items()}
        cabeza = {"t": to_rfc3339(t), "cuenta": self.nombre, "que": que, "toma": self._toma}
        self.libro.append(cabeza | en_texto(datos | {"bolsas": bolsas}))


def en_texto(dicho: Any) -> Any:
    """A number of the account as JSON keeps it without losing a digit."""
    if isinstance(dicho, Decimal):
        return str(dicho)
    if isinstance(dicho, datetime):
        return to_rfc3339(dicho)
    if isinstance(dicho, date):
        return dicho.isoformat()
    if isinstance(dicho, Entre | Coste):
        return {c.name: en_texto(getattr(dicho, c.name)) for c in fields(dicho)}
    if isinstance(dicho, Mapping):
        return {k: en_texto(v) for k, v in dicho.items()}
    if isinstance(dicho, list | tuple):
        return [en_texto(x) for x in dicho]
    return dicho
