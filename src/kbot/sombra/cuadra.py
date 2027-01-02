"""A second program for the same two accounts (``02`` §12.9.10, SB12).

    python -m kbot.sombra.cuadra --capturas DIR --salida DIR

**It imports nothing of kbot.** It reads the captures by itself and makes again, with other code and
more digits, every line of both books and the figures of ``resumen.json``: prices, fees, financing,
charge, conversions, deliveries, value, what it costs above the study, the accounts of outside and
the stops that come out of those figures, hour by hour and toma by toma. The first thing that is not
the same stops it, and it says which one.

**It takes from the book what was asked for, and when.** Whether that was what the portfolio had to
ask for is not looked at here. Neither is the third stop, which comes from what was decided, nor how
much could be seen and what is concluded from it: the tests of who follows the tomas do that."""

from __future__ import annotations

import argparse
import copy
import functools
import gzip
import hashlib
import json
import re
import sys
import zlib
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Any, Final

D = Decimal
CERO: Final = D(0)
CIFRAS: Final = Context(prec=70)
CASI: Final = D("1e-20")  # what can come from counting with other digits
HORA, DIA = timedelta(hours=1), timedelta(days=1)
RAIZ: Final = Path(__file__).resolve().parents[3]
KRAKEN: Final = "https://futures.kraken.com"
LISTA: Final = f"{KRAKEN}/derivatives/api/v3/instruments"
PRECIOS: Final = f"{KRAKEN}/derivatives/api/v3/tickers"
LIBRO: Final = f"{KRAKEN}/derivatives/api/v3/orderbook?symbol="
VELAS: Final = f"{KRAKEN}/api/charts/v1"
CONTADO: Final = "https://api.kraken.com/0/public/Depth?pair={}USD&count=500"
MONEDAS: Final = {"XBT": "XXBTZUSD", "ETH": "XETHZUSD"}
FUERA: Final = ("baja", "alta")

Tres = tuple[Decimal, Decimal, Decimal]  # that of the centre, the least and the most


class NoCuadra(Exception):
    """The first thing that is not the same."""


def exige(se_cumple: object, dice: str) -> None:
    if not se_cumple:
        raise NoCuadra(dice)


# The captures.


def momento(texto: str) -> datetime:
    t = datetime.fromisoformat(texto)
    if t.utcoffset() is None:
        raise ValueError(texto)
    return t.astimezone(UTC)


def cifra(x: Any) -> Decimal | None:
    if type(x) not in (int, str, Decimal):
        return None
    try:
        n = D(x)
    except ArithmeticError:
        return None
    return n if n.is_finite() else None


def positiva(x: Any) -> Decimal | None:
    n = cifra(x)
    return None if n is None or n <= 0 else n


def _no_es_json(x: str) -> Any:
    raise ValueError(x)


@dataclass(frozen=True)
class Oferta:
    """A book: what one finds if one buys (1) and if one sells (-1), the best first."""

    lados: Mapping[int, list[tuple[Decimal, Decimal]]]
    pedido: datetime
    recibido: datetime

    @property
    def medio(self) -> Decimal:
        return (self.lados[1][0][0] + self.lados[-1][0][0]) / 2

    def hay(self, signo: int, limite: Decimal | None) -> Decimal:
        return sum((q for _, q in self._cerca(signo, limite)), CERO)

    def cuesta(self, signo: int, cuanto: Decimal, limite: Decimal | None) -> Decimal:
        """The money of the first ``cuanto`` of one side."""
        dinero, quedan = CERO, cuanto
        for precio, q in self._cerca(signo, limite):
            dinero += precio * max(CERO, min(q, quedan))
            quedan -= q
        return dinero

    def _cerca(self, signo: int, limite: Decimal | None) -> list[tuple[Decimal, Decimal]]:
        medio, suyas = self.medio, self.lados.get(signo, [])  # of nothing, there is always enough
        return [x for x in suyas if limite is None or abs(x[0] - medio) <= limite * medio]


def _oferta(compras: Any, ventas: Any, pedido: datetime, recibido: datetime) -> Oferta | None:
    lados = {}
    for signo, filas in ((1, ventas), (-1, compras)):
        suyas = []
        for fila in filas if isinstance(filas, list) else []:
            if not isinstance(fila, list) or len(fila) < 2:
                return None
            precio, q = positiva(fila[0]), cifra(fila[1])
            if precio is None or q is None or q < 0:
                return None
            if q > 0:
                suyas.append((precio, q))
        lados[signo] = sorted(suyas, key=lambda x: signo * x[0])
    if not lados[1] or not lados[-1] or lados[1][0][0] <= lados[-1][0][0]:
        return None
    return Oferta(lados, pedido, recibido)


class Foto:
    """A toma: what was answered, and nothing that was not."""

    def __init__(self, linea: Mapping[str, Any], cuerpo: bytes):
        self.clase, self.de, self.huella = linea["fuente"], linea["de"], linea["sha256"]
        _, *filas, _ = map(json.loads, cuerpo.splitlines())
        self.dice: dict[str, tuple[Any, datetime, datetime]] = {}
        for x in filas:
            if x.get("codigo") != 200 or "cuerpo" not in x:
                continue
            try:
                dicho = json.loads(x["cuerpo"], parse_float=D, parse_constant=_no_es_json)
            except (ValueError, ArithmeticError, RecursionError):
                continue
            mal = not isinstance(dicho, dict) or dicho.get("error")
            if not mal and dicho.get("result") != "error":
                self.dice[x["url"]] = dicho, momento(x["pedida"]), momento(x["recibida"])
        self.tickers = self._lista(PRECIOS, "tickers")
        self.contratos = self._lista(LISTA, "instruments")
        self.marcas = {
            s: p for s, x in self.tickers.items() if (p := positiva(x.get("markPrice"))) is not None
        }
        self.tasas = {
            s: p for s, x in self.tickers.items() if (p := cifra(x.get("fundingRate"))) is not None
        }
        self.indices = {m: p for m in MONEDAS if (p := self._indice(m)) is not None}
        self.acabada = max((x[2] for x in self.dice.values()), default=linea["t"])
        # What decides the orders of a day had all come at this moment.
        self.decidida = max(
            (x[2] for url, x in self.dice.items() if url == LISTA or "/trade/" in url),
            default=datetime.min.replace(tzinfo=UTC),
        )

    def _lista(self, url: str, campo: str) -> dict[str, Mapping[str, Any]]:
        filas = self.dice[url][0].get(campo) if url in self.dice else None
        return {
            x["symbol"]: x
            for x in (filas if isinstance(filas, list) else [])
            if isinstance(x, dict) and isinstance(x.get("symbol"), str)
        }

    def _indice(self, moneda: str) -> Decimal | None:
        trimestrales = [s for s in self.tickers if re.fullmatch(rf"FF_{moneda}USD_\d{{6}}", s)]
        for s in (*sorted(trimestrales), f"PF_{moneda}USD"):
            precio = positiva(self.tickers.get(s, {}).get("indexPrice"))
            if precio is not None:
                return precio
        return None

    def oferta(self, de: str) -> Oferta | None:
        """That of a contract, or that of spot of a coin."""
        url, campo = (CONTADO.format(de), "result") if de in MONEDAS else (LIBRO + de, "orderBook")
        if url not in self.dice:
            return None
        dicho, *cuando = self.dice[url]
        libro = dicho.get(campo)
        if de in MONEDAS and isinstance(libro, dict):
            libro = libro.get(MONEDAS[de])
        if not isinstance(libro, dict):
            return None
        return _oferta(libro.get("bids"), libro.get("asks"), *cuando)

    def velas(self, serie: str, paso: str) -> Iterator[tuple[str, datetime, Mapping[str, Any]]]:
        for url in sorted(self.dice):
            if url.startswith(f"{VELAS}/{serie}/") and f"/{paso}?" in url:
                filas = self.dice[url][0].get("candles")
                for x in filas if isinstance(filas, list) else []:
                    if isinstance(x, dict) and isinstance(x.get("time"), int):
                        t = datetime.fromtimestamp(x["time"] / 1000, UTC)
                        yield url.removeprefix(f"{VELAS}/{serie}/").split("/")[0], t, x


def _de_que_hora(clase: str, t: datetime) -> datetime | None:
    """Up to five minutes late."""
    dia = datetime(t.year, t.month, t.day, tzinfo=UTC)
    if clase == "diaria":
        cuales = {dia: dia + timedelta(seconds=220)}
    elif clase == "horaria":
        horas = [dia + n * HORA for n in range(24)] + [dia + timedelta(minutes=500)]
        cuales = {h: h + timedelta(seconds=40) for h in horas}
    else:
        return None
    suyas = [h for h, toca in cuales.items() if toca <= t <= toca + timedelta(minutes=5)]
    return suyas[0] if suyas else None


def lineas(carpeta: Path) -> list[dict[str, Any]]:
    """Of each hour, the first toma."""
    todas = {}
    for fichero in carpeta.glob("*/indice.jsonl"):
        for texto in fichero.read_bytes().splitlines():
            try:
                x = json.loads(texto)
                t = momento(x["empezada"])
                x |= {"t": t, "de": _de_que_hora(x["fuente"], t)}
                todas[x["sha256"]] = x | {"ruta": fichero.parent / x["archivo"]}
            except (ValueError, KeyError, TypeError):
                continue
    buenas: dict[tuple[str, datetime], dict[str, Any]] = {}
    for x in sorted(todas.values(), key=lambda x: (x["t"], x["fuente"], x["sha256"])):
        if x["de"] is not None:
            buenas.setdefault((x["fuente"], x["de"]), x)
    return list(buenas.values())


def abre(linea: Mapping[str, Any]) -> Foto:
    cuerpo = gzip.decompress(linea["ruta"].read_bytes())
    exige(
        hashlib.sha256(cuerpo).hexdigest() == linea["sha256"],
        f"{linea['archivo']}: la captura no es la de su línea",
    )
    return Foto(linea, cuerpo)


# Two figures.


def compara(donde: str, sale: Any, dice: Any) -> None:
    """What comes out here and what is written. A number is written as a text."""
    if isinstance(sale, tuple):
        sale = _tres(sale)
    if isinstance(sale, Mapping):
        exige(
            isinstance(dice, Mapping) and sale.keys() == dice.keys(),
            f"{donde}: sale {sorted(sale)} y dice {sorted(dice) if dice else dice}",
        )
        for k, x in sale.items():
            compara(f"{donde}, {k}", x, dice[k])
    elif isinstance(sale, list):
        exige(isinstance(dice, list) and len(sale) == len(dice), f"{donde}: no son las mismas")
        for n, (x, y) in enumerate(zip(sale, dice, strict=True)):
            compara(f"{donde}, {n}", x, y)
    elif isinstance(sale, Decimal):
        otra = cifra(dice) if isinstance(dice, str) else None
        bien = otra is not None and abs(sale - otra) <= CASI * max(D(1), abs(sale))
        exige(bien, f"{donde}: sale {sale:.12f} y dice {dice}")
    elif isinstance(sale, datetime):
        exige(
            isinstance(dice, str) and momento(dice) == sale, f"{donde}: sale {sale} y dice {dice}"
        )
    else:
        sale = sale.isoformat() if isinstance(sale, date) else sale
        exige(type(sale) is type(dice) and sale == dice, f"{donde}: sale {sale} y dice {dice}")


def _tres(x: Tres) -> dict[str, Decimal]:
    return dict(zip(("centro", "menor", "mayor"), x, strict=True))


def las_tres(cifras: Mapping[str, Decimal], *, desde_cero: bool = False) -> Tres:
    de_fuera = [cifras[x] for x in FUERA if x in cifras] or [cifras["centro"]]
    return cifras["centro"], CERO if desde_cero else min(de_fuera), max(de_fuera)


def mas(*sumandos: Tres) -> Tres:
    c, a, b = (sum(x, CERO) for x in zip((CERO,) * 3, *sumandos, strict=True))
    return c, a, b


def menos(x: Tres, y: Tres) -> Tres:
    return x[0] - y[0], x[1] - y[2], x[2] - y[1]


def entre(x: Tres, y: Tres) -> Tres | None:
    """The quotient, by all the corners; none, if what divides may be zero."""
    if min(y) <= 0:
        return None
    esquinas = [a / b for a in x[1:] for b in y[1:]]
    return x[0] / y[0], min(esquinas), max(esquinas)


# An account.


@dataclass
class Bolsa:
    usd: Decimal
    tiene: dict[str, Decimal]
    vale: Decimal  # in the last hour that is known
    hueco: Decimal = CERO  # the most that has been missing in this hour
    hueco_del_dia: Decimal = CERO  # what was missing when the day began
    cargo: Decimal = CERO
    cargo_estudio: Decimal = CERO
    convertido: Decimal = CERO
    horas: Decimal = CERO  # its value, added up hour by hour
    seca: bool = False


@dataclass
class Contrato:
    piezas: dict[str, Decimal]
    entrada: Decimal
    desde: datetime

    @property
    def neta(self) -> Decimal:
        return sum(self.piezas.values(), CERO)


@dataclass
class Par:
    contrato: str
    entrega: Tres | None = None


@dataclass
class Negocio:
    """What was done once, in a market, with its interval."""

    t: datetime
    mercado: str
    a_medio: Tres
    pagado: Tres
    distancia: Tres
    comision: Tres
    estudio: Tres

    @property
    def coste(self) -> dict[str, Tres]:
        campos = ("a_medio", "pagado", "distancia", "comision", "estudio")
        return {x: getattr(self, x) for x in campos}


class Numeros:
    """Those of ``cartera66.json``."""

    def __init__(self, ruta: Path):
        dicho = json.loads(ruta.read_bytes())
        self.capital = D(dicho["capital"])
        self.revisiones = [momento(f"{x}T00:00:00Z") for x in dicho["revisiones"]]
        self.ultimo = momento(f"{dicho['ultimo_cierre']}T00:00:00Z") + DIA
        e, c, s, p = (dicho[x] for x in ("ejecucion", "cuenta", "estudio", "paradas"))
        self.limite, self.futuros = D(e["limite"]), D(e["comision_futuros"])
        self.niveles = [(D(desde), D(tanto)) for desde, tanto in e["comision_contado"]]
        self.ventana = e["dias_de_volumen"] * DIA
        self.juntos = timedelta(seconds=e["segundos_entre_libros"])
        self.cargo, self.conversion = D(c["cargo_hora"]), D(c["conversion"])
        self.de_las_monedas, self.castigo = D(c["monedas_en_garantia"]), D(c["castigo_retirado"])
        self.sin_tabla = tuple(map(D, c["garantia_sin_tabla"]))
        self.cobra = {"perpetuo": D(s["perpetuo"]), "contado": D(s["contado"]),
                      "futuro": D(s["futuro"])}  # fmt: skip
        self.financiacion = D(s["financiacion"])
        self.cae, self.exceso = D(p["valor"]), D(p["exceso"])
        self.caro = {x: D(p[f"coste_{x}"]) for x in ("perpetuo", "futuro", "contado")}
        self.hecho = D(p["hecho"])


@dataclass
class Estado:
    """What an account has. It can be copied, to try an order on the copy."""

    bolsas: dict[str, Bolsa]
    abiertos: dict[str, Contrato] = field(default_factory=dict)
    en_la_hora: dict[str, list[Decimal]] = field(default_factory=dict)  # paid; that of the study


class Repaso:
    """One of the two books, made again line by line."""

    def __init__(self, nombre: str, apuntes: list[dict[str, Any]], de: Comprobador):
        self.nombre, self.apuntes, self.de, self.n = nombre, apuntes, de, de.numeros
        self.i = 0  # the next line
        self.t = self.antes = self.hora = de.arranque  # now, the last line, and the hour
        capital = self.n.capital
        self.e = Estado({x: Bolsa(capital, dict.fromkeys(MONEDAS, CERO), capital)
                         for x in ("centro", *FUERA)})  # fmt: skip
        self.pares: dict[str, Par] = {}
        self.marcas: dict[str, Decimal] = {}
        self.al_empezar: dict[str, Decimal] = {}
        self.indices: dict[str, Decimal] = {}
        self.tablas: dict[str, list[Tres]] = {}
        self.pasos: dict[str, int] = {}  # the decimals that each contract admits
        self.tasas: dict[str, Decimal] = {}
        self.de_ahora: set[str] = set()  # the rates of this same hour
        self.listas: list[set[str]] = [set(), set()]  # the contracts of the last two days
        self.lista: Mapping[str, Mapping[str, Any]] = {}
        self.foto: Foto | None = None
        self.apartadas: dict[str, Bolsa] = {}  # those that a doubt has just left
        self.vencio = False
        self.gastado: dict[tuple[str, int], Decimal] = defaultdict(lambda: CERO)
        self.negocios: list[Negocio] = []
        self.pendientes: list[tuple[str, str, Decimal, Decimal]] = []  # to know their opening
        self.ordenan: set[str] = set()  # the pieces of which there has been an order
        self.demoras: list[Tres] = []
        self.financiacion = self.supuesto = CERO
        self.vueltas = 0
        self.dudas: list[dict[str, Any]] = []
        self.valores: list[tuple[datetime, bool, Decimal, Tres | None, Decimal]] = []
        self.mayor: Tres = (capital,) * 3
        self.final: dict[str, Any] | None = None  # its figures, when it has closed everything
        self._linea(apuntes[0], {"que": "empieza", "capital": capital}, toma="")
        self.i = 1

    # What is known.

    def aprende(self, foto: Foto) -> None:
        self.foto = foto
        self.gastado.clear()
        self.marcas |= foto.marcas
        self.indices |= foto.indices
        if foto.contratos:
            self.lista = foto.contratos
            self.listas = [self.listas[1], set(foto.contratos)]
            for s, x in foto.contratos.items():
                self.tablas[s] = _tabla(x)
                if type(x.get("contractValueTradePrecision")) is int:
                    self.pasos[s] = x["contractValueTradePrecision"]
        for b in self.e.bolsas.values():
            b.hueco = max(b.hueco, self._falta(self.e, b))
        if self.en_punto(foto):
            self.tasas |= foto.tasas
            self.de_ahora = set(foto.tasas)
            self.al_empezar = dict(self.marcas)

    def en_punto(self, foto: Foto) -> bool:
        return foto.clase == "horaria" and foto.de == self.hora

    # Its lines, in order.

    def hay_mas(self) -> bool:
        return self.i < len(self.apuntes)

    def acaba_la_hora(self) -> None:
        """Its line, and what happens at that instant."""
        self._lee({"hora"})
        while self.hay_mas() and self._es_de_la_hora(self.apuntes[self.i]):
            self._lee(AL_ACABAR)
        donde = f"{self.nombre}, {self.hora}"
        exige(not self.apartadas, f"{donde}: una duda que no viene de nada")
        exige(not self._vencen(), f"{donde}: no ha vencido {self._vencen()}")
        exige(self.hora < self.n.ultimo or self._vacia(), f"{donde}: no se ha retirado todo")
        if self.hora in (self.n.revisiones[-1], self.n.ultimo) and self._vacia():
            self.final = self.balance(self.hora)

    def _es_de_la_hora(self, x: Mapping[str, Any]) -> bool:
        suya = self.foto is not None and x["toma"] == self.foto.huella
        return suya and x["que"] in AL_ACABAR and momento(x["t"]) == self.hora

    def pasa(self, foto: Foto) -> None:
        """What was done with a toma, until the account is valued with it, which is always."""
        que = ""
        while que != "valora":
            vacia, ultimo = self._vacia(), self.t
            que = self._lee(EN_UNA_TOMA)
        if vacia and foto.de >= self.n.revisiones[-1]:
            self.final = self.balance(ultimo)

    def _lee(self, cuales: Iterable[str]) -> str:
        """The next line, which has to be one of these."""
        exige(self.hay_mas(), f"{self.nombre}: se acaba en la hora de las {self.hora}")
        x = self.apuntes[self.i]
        donde = f"{self.nombre}, apunte {self.i} ({x['que']}, {x['t']})"
        exige(x["que"] in cuales, f"{donde}: aquí solo podía haber {sorted(cuales)}")
        self._apunte(x, donde)
        self.i += 1
        return x["que"]

    def _apunte(self, x: Mapping[str, Any], donde: str) -> None:
        t, que = momento(x["t"]), x["que"]
        if que == "hora":
            exige(t == self.hora + HORA, f"{donde}: no acaba la hora que tocaba")
        else:
            exige(self.t <= t and self.hora <= t < self.hora + HORA, f"{donde}: no es su hora")
        self.antes, self.t = self.t, t
        if que == "duda":
            exige(len(self.e.bolsas) == 3, f"{donde}: no quedaba ninguna")
            self.apartadas = {b: self.e.bolsas.pop(b) for b in FUERA}
            self.dudas.append({"t": t, "porque": x["porque"]})
            self._linea(x, {"que": que, "porque": str(x["porque"])})
            return
        exige(que in self.HACE, f"{donde}: no se conoce «{que}»")
        dudosa, sale = self.HACE[que](self, x, t)
        exige(
            dudosa == bool(self.apartadas),
            f"{donde}: {'es dudosa y no lo dice' if dudosa else 'la duda no viene de nada'}",
        )
        self.apartadas = {}
        self._linea(x, {"que": que} | sale)

    def _linea(self, x: Mapping[str, Any], sale: dict[str, Any], toma: str | None = None) -> None:
        """All of it has to be the same, and there cannot be anything else."""
        huella = toma if toma is not None else self.foto.huella if self.foto else ""
        bolsas = {n: [b.usd, *b.tiene.values()] for n, b in self.e.bolsas.items()}
        sale |= {"t": self.t, "cuenta": self.nombre, "toma": huella, "bolsas": bolsas}
        compara(f"{self.nombre}, apunte {self.i} ({x.get('que')}, {x.get('t')})", sale, x)

    def _vencen(self) -> list[str]:
        suyos = {m: self.pares[m].contrato for m in MONEDAS if m in self.pares}
        return [m for m, s in suyos.items() if s in self.e.abiertos and _vence(s) <= self.hora]

    def _vacia(self) -> bool:
        """All of it has been closed."""
        todas = self.e.bolsas.values()
        return not self.e.abiertos and not any(q for b in todas for q in b.tiene.values())

    # The lines, one kind after another. Each one returns whether the three accounts could have
    # been answered differently, and what has to be written.

    def _hora(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        flujos = {s: self._financia(self.e, s, t) for s in self.e.abiertos if s[:2] == "PF"}
        for s in sorted(flujos, key=lambda s: (flujos[s] >= 0, s)):
            for b in self.e.bolsas.values():
                b.usd += flujos[s]
            self._despues(self.e)
        for s, (pagado, estudio) in self.e.en_la_hora.items():
            sabida = s in self.de_ahora
            self.financiacion += pagado - estudio if sabida else max(CERO, pagado - estudio)
            self.supuesto += CERO if sabida else abs(pagado)
        cargos = {}
        for n, b in self.e.bolsas.items():
            cargos[n] = self.n.cargo * b.hueco
            b.cargo += cargos[n]
            b.usd -= cargos[n]
            self._convierte(b)
            b.hueco = self._falta(self.e, b)
            b.horas += b.vale
            if t.hour == 0:
                b.cargo_estudio += 12 * self.n.cargo * (b.hueco_del_dia + b.hueco)
                b.hueco_del_dia = b.hueco
        self.hora, self.de_ahora, self.al_empezar = t, set(), dict(self.marcas)
        self.e.en_la_hora = {}
        return False, {"financiacion": sum(flujos.values(), CERO), "cargo": cargos}

    def _vence(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        tocan = self._vencen()
        exige(tocan, f"{x['contrato']}: no vencía nada")
        moneda = tocan[0]
        contrato = self.pares[moneda].contrato
        estimada, cubierta = self.de.entrega(moneda, _vence(contrato))
        estimada = estimada or (self.marcas[contrato],) * 3
        oficial = self.de.oficiales.get(contrato)
        entrega = estimada if oficial is None else (oficial,) * 3
        f = self.e.abiertos.pop(contrato)
        for n, b in self.e.bolsas.items():
            # It is sold: what leaves less money is the highest.
            precio = {"centro": entrega[0], "baja": entrega[2], "alta": entrega[1]}[n]
            b.usd += f.neta * (precio - f.entrada) - abs(f.neta) * precio * self.n.futuros
        self.vencio, self.pares[moneda].entrega = True, entrega
        self.vueltas += 1
        self._despues(self.e)
        self.de.entregas.append({
            "cuenta": self.nombre, "contrato": contrato,
            "estimada": _tres(estimada) | {"cubierta": cubierta, "oficial": False},
            "usada": _tres(entrega) | {"cubierta": cubierta or oficial is not None,
                                       "oficial": oficial is not None},
            "dentro": estimada[1] <= entrega[0] <= estimada[2],
        })  # fmt: skip
        cubierta = cubierta or oficial is not None
        return not cubierta and self._habia_tres(), {
            "moneda": moneda, "contrato": contrato, "cantidad": f.neta, "entrega": [*entrega],
            "cubierta": cubierta, "oficial": oficial is not None,
        }  # fmt: skip

    def _retira(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        s = x["contrato"]
        exige(s in self.e.abiertos, f"{s}: no se tiene")
        falta = not any(s in lista for lista in self.listas)
        cuando = self.n.ultimo if not falta else max(self.antes, self._hay_foto().decidida)
        exige(t in (cuando, self.n.ultimo), f"{s}: no se había retirado")
        marca, f = self.marcas[s], self.e.abiertos[s]
        flujo = self._financia(self.e, s, t) if s[:2] == "PF" else CERO
        castigo = self.n.castigo * marca * sum(map(abs, f.piezas.values()), CERO)
        del self.e.abiertos[s]
        for b in self.e.bolsas.values():
            b.usd += flujo + f.neta * (marca - f.entrada) - castigo
        self._despues(self.e)
        return False, {
            "contrato": s, "marca": marca, "castigo": castigo, "financiacion": flujo,
        }  # fmt: skip

    def _retira_monedas(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        moneda = x["moneda"]
        exige(t == self.n.ultimo, f"{moneda}: todavía se podían vender")
        for b in self.e.bolsas.values():
            b.usd += b.tiene[moneda] * self.indices[moneda] * (1 - self.n.castigo)
            b.tiene[moneda] = CERO
        del self.pares[moneda]
        self._despues(self.e)
        return False, {"moneda": moneda, "indice": self.indices[moneda]}

    def _orden(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        """Of A or of C. What is done of it is as far as there is an offer."""
        foto, s, pide = self._hay_foto(), x["contrato"], D(x["pide"])
        se_hace_dice = x["que"] == "orden"
        oferta, signo = foto.oferta(s), 1 if pide > 0 else -1
        exige(oferta and self._se_negocia(foto, s), f"{s}: no tenía un libro válido")
        exige(oferta.pedido >= foto.decidida, f"{s}: su libro se pidió antes de decidir")
        exige(x["pieza"] in {"A", "C"} and t >= oferta.recibido and pide, f"{s}: no es una orden")
        self.ordenan.add(x["pieza"])
        exige(x["tocaba"] == self._tocaba(foto, x["pieza"]), f"{s}: no tocaba el {x['tocaba']}")
        suyo = self.e.abiertos.get(s, Contrato({}, CERO, t))
        queda = suyo.piezas.get(x["pieza"], CERO) + pide
        exige(queda == _al_paso(D(x["decidido"]), self.pasos[s]), f"{s}: no pide lo decidido")
        gastado, limite = self.gastado[s, signo], self.n.limite
        cuanto = min(abs(pide), max(CERO, oferta.hay(signo, limite) - gastado))
        dinero = oferta.cuesta(signo, gastado + cuanto, limite)
        dinero -= oferta.cuesta(signo, gastado, limite)
        q = signo * cuanto
        neta = self.e.abiertos[s].neta if s in self.e.abiertos else CERO
        reduce = neta * q < 0 and abs(q) <= abs(neta)
        exige(reduce or not q or self._es_europeo(s), f"{s}: no es para clientes europeos")
        dudosa, puede = False, bool(q)
        if q and not reduce:
            prueba = self._copia()
            self._negocia(prueba, t, x["pieza"], s, q, dinero, oferta.medio)
            llegan = self._llegan(prueba)
            dudosa = len(llegan) > 1 and llegan["alta"] and not llegan["baja"]
            puede = llegan["centro"]
        exige(puede == se_hace_dice, f"{s}: {'cabía' if puede else 'no cabía'} y dice lo contrario")
        suyo = {
            "pieza": x["pieza"], "contrato": s, "tocaba": x["tocaba"], "decidido": D(x["decidido"]),
            "pide": pide, "pedido": oferta.pedido, "recibido": oferta.recibido,
            "medio": oferta.medio,
        }  # fmt: skip
        if not puede:
            return dudosa, {"accion": "orden"} | suyo
        hecho = self._negocia(self.e, t, x["pieza"], s, q, dinero, oferta.medio)
        self.gastado[s, signo] += cuanto
        suya = self._apunta_negocio(t, "perpetuo", {"centro": (q, dinero)}, oferta.medio,
                                    self.n.futuros)  # fmt: skip
        self.pendientes.append((s, x["tocaba"], q, oferta.medio))
        return dudosa, suyo | {"coste": suya} | hecho

    def _tocaba(self, foto: Foto, pieza: str) -> str:
        """A, each day; C, each Monday; and on the last one, all of it is closed."""
        dia = foto.de - foto.de.weekday() * DIA if pieza == "C" else foto.de
        return min(dia, self.n.revisiones[-1]).date().isoformat()

    def _rechaza(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        exige(x["accion"] in {"orden", "abre", "encadena", "cierra"}, "rechaza otra cosa")
        return (self._orden if x["accion"] == "orden" else self._pareja)(x, t)

    def _pareja(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        """Both legs, or nothing: coins in a quantity and that many of the future sold; or, on the
        last day, all of it closed."""
        accion, moneda, s = x.get("accion", x["que"]), x["moneda"], x["contrato"]
        cierra, foto, q = accion == "cierra", self._hay_foto(), D(x["cantidad"])
        contado, futuro = foto.oferta(moneda), foto.oferta(s)
        exige(contado and futuro and self._se_negocia(foto, s), f"{s}: falta uno de sus libros")
        exige(abs(contado.recibido - futuro.recibido) < self.n.juntos, f"{s}: no llegaron juntos")
        exige(t == max(self.antes, contado.recibido, futuro.recibido), f"{s}: no fue entonces")
        exige(q > 0 and q == _al_paso(q, self.pasos[s]), f"{s}: no es una cantidad suya")
        if cierra:
            exige(self.e.abiertos[s].neta == -q, f"{s}: no lo cierra entero")
        else:
            exige(s[:6] == f"FF_{moneda}" and self._es_europeo(s), f"{s}: no es el de {moneda}")
            abierta = moneda in self.pares and self.pares[moneda].contrato in self.e.abiertos
            exige(not abierta, f"{moneda}: ya había una pareja")
        todas = self.e.bolsas | self.apartadas
        cambian = {n: (CERO if cierra else q) - b.tiene[moneda] for n, b in todas.items()}
        cruzan = min(cambian.values()) < 0 < max(cambian.values())
        varias = len(todas) > 1
        dudosa = varias and accion == "abre" and any(b.tiene[moneda] for b in todas.values())
        limite, signo = self.n.limite, 1 if cierra else -1
        puede = futuro.hay(signo, limite) >= q
        if puede:
            caben = {n: contado.hay(_signo(y), limite) >= abs(y) for n, y in cambian.items()}
            fuera = [caben[n] for n in FUERA if n in caben]
            dudosa = dudosa or len(set(fuera)) > 1 or (cruzan and not all(fuera))
            puede = caben["centro"]
        tantos = self._tantos(t)
        if puede:
            dudosa = dudosa or (varias and tantos[1] != tantos[2])
        dinero = futuro.cuesta(signo, q, limite)
        if puede and not cierra:
            quienes = ["centro"] if dudosa else list(todas)
            prueba = self._copia(quienes)
            pagan = self._cambia(prueba, moneda, cambian, contado, tantos[0])
            self._negocia(prueba, t, "P", s, -q, dinero, futuro.medio)
            llegan = {n: si and pagan[n] for n, si in self._llegan(prueba).items()}
            if len(llegan) > 1:
                dudosa = not llegan["baja"] and (cruzan or llegan["alta"])
            puede = llegan["centro"]
        exige(puede == (x["que"] != "rechaza"), f"{s}: dice que {x['que']}, y no")
        libros = (contado, futuro)
        suyo = {
            "moneda": moneda, "contrato": s, "cantidad": q, "pedidos": [y.pedido for y in libros],
            "recibidos": [y.recibido for y in libros], "medios": [y.medio for y in libros],
        }  # fmt: skip
        if not puede:
            return dudosa, {"accion": accion} | suyo
        cambian = {n: cambian[n] for n in self.e.bolsas}
        tenian = {n: b.tiene[moneda] for n, b in self.e.bolsas.items()}
        self._cambia(self.e, moneda, cambian, contado, tantos[0])
        hecho = self._negocia(self.e, t, "P", s, signo * q, dinero, futuro.medio)
        compra = self._apunta_negocio(
            t, "contado", {n: (y, contado.cuesta(_signo(y), abs(y), limite))
                           for n, y in cambian.items()}, contado.medio, tantos[0],
        )  # fmt: skip
        vende = self._apunta_negocio(t, "futuro", {"centro": (q, dinero)}, futuro.medio,
                                     self.n.futuros)  # fmt: skip
        anterior = self.pares.get(moneda)
        if cierra:
            del self.pares[moneda]
        else:
            if anterior is not None and anterior.entrega is not None:
                self._tardo(tenian, anterior.entrega, contado.medio)
            self.pares[moneda] = Par(s)
        return dudosa, suyo | hecho | {
            "cambia": cambian, "tanto": tantos[0], "contado": compra, "futuro": vende,
        }  # fmt: skip

    def _vende(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        """Each purse, all that it has and that fits."""
        moneda, oferta = x["moneda"], self._hay_foto().oferta(x["moneda"])
        exige(oferta and moneda in self.pares, f"{moneda}: no se podían vender")
        exige(self.pares[moneda].contrato not in self.e.abiertos, f"{moneda}: cubren un futuro")
        exige(t == max(self.antes, oferta.recibido), f"{moneda}: no fue entonces")
        tantos, hay = self._tantos(t), oferta.hay(-1, self.n.limite)
        dudosa = self._habia_tres() and tantos[1] != tantos[2]
        venden = {n: min(b.tiene[moneda], hay) for n, b in self.e.bolsas.items()}
        exige(any(venden.values()), f"{moneda}: no se vendía nada")
        cambian = {n: -y for n, y in venden.items()}
        self._cambia(self.e, moneda, cambian, oferta, tantos[0])
        coste = self._apunta_negocio(
            t, "contado",
            {n: (y, oferta.cuesta(-1, -y, self.n.limite)) for n, y in cambian.items()},
            oferta.medio, tantos[0],
        )  # fmt: skip
        entrega = self.pares[moneda].entrega
        if entrega is not None:
            self._tardo(venden, entrega, oferta.medio)
        if not any(b.tiene[moneda] for b in self.e.bolsas.values()):
            del self.pares[moneda]
        return dudosa, {
            "moneda": moneda, "cambia": cambian, "tanto": tantos[0], "contado": coste,
            "pedidos": [oferta.pedido], "recibidos": [oferta.recibido], "medios": [oferta.medio],
        }  # fmt: skip

    def _valora(self, x: Mapping[str, Any], t: datetime) -> tuple[bool, dict[str, Any]]:
        foto = self._hay_foto()
        exige(t == max(self.antes, foto.acabada), "no se valora cuando acaba la toma")
        for s in self.e.abiertos:
            exige(not foto.contratos or any(s in y for y in self.listas), f"{s}: se ha retirado")
        todas = self.e.bolsas | self.apartadas
        tienen = any(q for b in todas.values() for q in b.tiene.values())
        tantos = self._tantos(t) if tienen else (CERO,) * 3
        dudosa = len(todas) > 1 and tantos[1] != tantos[2]
        sueltos: dict[str, Decimal | None] = {}
        for n, b in todas.items():
            sueltos[n] = CERO
            for m, q in b.tiene.items():
                sueltos[n] = _suma(sueltos[n], _cerrar(foto.oferta(m) if q else None, q))
            if sueltos[n] is not None:
                sueltos[n] *= 1 - tantos[0]  # type: ignore[operator]
        for m in MONEDAS:
            llega = {_cerrar(foto.oferta(m) if b.tiene[m] else None, b.tiene[m]) is None
                     for b in todas.values()}  # fmt: skip
            dudosa = dudosa or len(llega) > 1
        perpetuos = {s: f for s, f in self.e.abiertos.items() if s[:2] == "PF"}
        comun: Decimal | None = sum(
            (f.neta * (self.marcas[s] - f.entrada) for s, f in perpetuos.items()), CERO
        )
        if not perpetuos.keys() <= foto.marcas.keys():
            comun = None
        for s, f in self.e.abiertos.items():
            if s[:2] == "FF":
                paga = _cerrar(foto.oferta(s), f.neta)
                gana = None if paga is None else -f.neta * f.entrada - paga * (1 + self.n.futuros)
                comun = _suma(comun, gana)
        valen = {n: _suma(_suma(b.usd, comun), sueltos[n]) for n, b in self.e.bolsas.items()}
        valor = None
        if all(y is not None for y in valen.values()):
            valor = las_tres(valen)  # type: ignore[arg-type]
            if self.en_punto(foto):
                for n, b in self.e.bolsas.items():
                    b.vale = valen[n]  # type: ignore[assignment]
        saben = {n: all(m in foto.indices for m, q in b.tiene.items() if q)
                 for n, b in todas.items()}  # fmt: skip
        dudosa = dudosa or len(set(saben.values())) > 1
        garantia = None
        if self.e.abiertos.keys() <= foto.marcas.keys() and saben["centro"]:
            garantia = las_tres({n: self._garantia(self.e, b) for n, b in self.e.bolsas.items()})
        mantener, en_punto = self._exigen(self.e, 2), self.en_punto(foto)
        if valor is not None:
            self.valores.append((t, en_punto, valor[0], garantia, mantener))
        elif garantia is not None:
            self.valores.append((t, False, self.mayor[0], garantia, mantener))
        self._mira_las_paradas(t, valor, garantia, mantener, en_punto=en_punto)
        return dudosa, {
            "en_punto": en_punto, "valor": valor, "garantia": garantia, "mantener": mantener,
        }  # fmt: skip

    HACE: Final = {
        "hora": _hora, "vence": _vence, "retira": _retira, "retira_monedas": _retira_monedas,
        "orden": _orden, "rechaza": _rechaza, "abre": _pareja, "encadena": _pareja,
        "cierra": _pareja, "vende": _vende, "valora": _valora,
    }  # fmt: skip

    # The arithmetic.

    def _copia(self, quienes: Iterable[str] | None = None) -> Estado:
        todas = self.e.bolsas | self.apartadas
        otra = copy.deepcopy(self.e)
        otra.bolsas = {n: copy.deepcopy(todas[n]) for n in quienes or todas}
        return otra

    def _habia_tres(self) -> bool:
        return len(self.e.bolsas) + len(self.apartadas) == 3

    def _hay_foto(self) -> Foto:
        if self.foto is None:
            raise NoCuadra(f"{self.nombre}: todavía no había ninguna toma")
        return self.foto

    def _se_negocia(self, foto: Foto, s: str) -> bool:
        suyo, ahora = self.lista.get(s, {}), foto.tickers.get(s)
        para = [x.get(y) for x in (suyo, ahora or {}) for y in ("suspended", "postOnly")]
        return suyo.get("tradeable") is True and ahora is not None and not any(para)

    def _es_europeo(self, s: str) -> bool:
        donde = self.lista.get(s, {}).get("platformsPermitted")
        return isinstance(donde, list) and "europa" in donde

    def _falta(self, e: Estado, b: Bolsa) -> Decimal:
        abierto = sum((f.neta * (self.marcas[s] - f.entrada) for s, f in e.abiertos.items()), CERO)
        return max(CERO, -b.usd - abierto)

    def _convierte(self, b: Bolsa) -> None:
        if abs(b.usd) < CASI:
            b.usd = CERO
        for m in MONEDAS:
            hay = b.tiene[m] * self.indices[m] if b.tiene[m] else CERO
            hacen_falta = -b.usd / (1 - self.n.conversion)
            if hacen_falta <= 0 or not hay:
                continue
            todo = hay <= hacen_falta
            vende = hay if todo else hacen_falta
            b.convertido += vende * self.n.conversion
            b.usd = b.usd + vende * (1 - self.n.conversion) if todo else CERO
            b.tiene[m] = CERO if todo else b.tiene[m] - vende / self.indices[m]
        b.seca = b.seca or (self.vencio and b.usd < -CASI)

    def _despues(self, e: Estado) -> None:
        """After each thing that happens: first the conversion, and then what is missing."""
        for b in e.bolsas.values():
            self._convierte(b)
            b.hueco = max(b.hueco, self._falta(e, b))

    def _financia(self, e: Estado, s: str, hasta: datetime) -> Decimal:
        f, suyo = e.abiertos[s], e.en_la_hora.setdefault(s, [CERO, CERO])
        parte = D((hasta - f.desde) // timedelta(microseconds=1)) / 3_600_000_000
        pagado = f.neta * self.tasas.get(s, CERO) * parte
        compradas = sum((q for q in f.piezas.values() if q > 0), CERO)
        marca = self.al_empezar.get(s, self.marcas[s])
        suyo[0] += pagado
        suyo[1] += compradas * marca * self.n.financiacion * parte / 8760
        f.desde = hasta
        return -pagado

    def _negocia(
        self, e: Estado, t: datetime, pieza: str, s: str, q: Decimal, dinero: Decimal,
        medio: Decimal,
    ) -> dict[str, Any]:  # fmt: skip
        """The future of an order. What it closes is realised against the mean it was opened at."""
        f = e.abiertos.get(s)
        if f is None:
            if s not in self.marcas:
                self.marcas[s] = medio
            f = e.abiertos[s] = Contrato({}, CERO, t)
        flujo = self._financia(e, s, t) if s[:2] == "PF" else CERO
        neta, precio = f.neta, dinero / abs(q)
        cierra = min(abs(neta), abs(q)) if neta * q < 0 else CERO
        realiza = cierra * (precio - f.entrada) * _signo(neta)
        queda = neta + q
        if not cierra:
            f.entrada = (abs(neta) * f.entrada + dinero) / abs(queda)
        elif neta * queda < 0:
            f.entrada = precio
        f.piezas[pieza] = f.piezas.get(pieza, CERO) + q
        if not any(f.piezas.values()):
            del e.abiertos[s]
        comision = dinero * self.n.futuros
        for b in e.bolsas.values():
            b.usd += flujo + realiza - comision
        self._despues(e)
        return {"hace": q, "dinero": dinero, "financiacion": flujo, "realizado": realiza,
                "comision": comision}  # fmt: skip

    def _cambia(
        self, e: Estado, moneda: str, cambian: Mapping[str, Decimal], libro: Oferta, tanto: Decimal
    ) -> dict[str, bool]:
        """Coins that each purse buys or sells. Returns who had dollars for it."""
        pagan = {}
        for n, b in e.bolsas.items():
            q = cambian[n]
            dinero = libro.cuesta(_signo(q), abs(q), self.n.limite)
            b.usd -= _signo(q) * dinero + dinero * tanto
            b.tiene[moneda] += q
            pagan[n] = q <= 0 or b.usd >= 0
        self._despues(e)
        return pagan

    def _garantia(self, e: Estado, b: Bolsa) -> Decimal:
        abierto = sum((f.neta * (self.marcas[s] - f.entrada) for s, f in e.abiertos.items()), CERO)
        monedas = sum((q * self.indices[m] for m, q in b.tiene.items() if q), CERO)
        return b.usd + abierto + self.n.de_las_monedas * monedas

    def _exigen(self, e: Estado, cual: int) -> Decimal:
        """To open (1) or to maintain (2): of each coin, the bigger of its two sides."""
        lados: dict[tuple[str, int], Decimal] = defaultdict(lambda: CERO)
        for s, f in e.abiertos.items():
            dinero = abs(f.neta) * self.marcas[s]
            tanto = self.n.sin_tabla[cual - 1]
            for fila in self.tablas.get(s, []):
                tanto = fila[cual] if fila[0] <= dinero else tanto
            lados[s[3:].split("USD")[0], _signo(f.neta)] += dinero * tanto
        monedas = {m for m, _ in lados}
        return sum((max(lados[m, 1], lados[m, -1]) for m in monedas), CERO)

    def _llegan(self, e: Estado) -> dict[str, bool]:
        exigen = self._exigen(e, 1)
        return {n: self._garantia(e, b) >= exigen for n, b in e.bolsas.items()}

    def _tantos(self, t: datetime) -> Tres:
        """The fee of spot, with what was traded in the thirty days before: that of the centre, with
        the least that any could have traded, and with the most."""
        suyos = [x.pagado for x in self.negocios
                 if x.mercado == "contado" and t - x.t < self.n.ventana]  # fmt: skip
        c, a, b = (max(y for y in self.n.niveles if y[0] <= x)[1] for x in mas(*suyos))
        return c, a, b

    def _apunta_negocio(
        self, t: datetime, mercado: str, hacen: Mapping[str, tuple[Decimal, Decimal]],
        medio: Decimal, tanto: Decimal,
    ) -> dict[str, Tres]:  # fmt: skip
        signos = {_signo(q) for q, _ in hacen.values() if q}
        cifras: dict[str, dict[str, Decimal]] = defaultdict(dict)
        for n, (q, dinero) in hacen.items():
            cifras["a_medio"][n] = abs(q) * medio
            cifras["pagado"][n] = dinero
            cifras["distancia"][n] = abs(dinero - abs(q) * medio)
            cifras["comision"][n] = dinero * tanto
            cifras["estudio"][n] = abs(q) * medio * self.n.cobra[mercado]
        suyo = {k: las_tres(v, desde_cero=len(signos) > 1) for k, v in cifras.items()}
        self.negocios.append(Negocio(t, mercado, **suyo))
        return suyo

    def _tardo(self, cuantas: Mapping[str, Decimal], entrega: Tres, medio: Decimal) -> None:
        q = las_tres(cuantas)
        centro = q[0] * (entrega[0] - medio)
        bordes = [a * (b - medio) for a in q[1:] for b in entrega[1:]]
        uno = len(self.e.bolsas) == 1
        self.demoras.append((centro,) * 3 if uno else (centro, min(bordes), max(bordes)))

    # What it has cost.

    @property
    def acotan(self) -> bool:
        return len(self.e.bolsas) == 3

    def seca(self) -> bool:
        return any(b.seca for b in self.e.bolsas.values())

    def partidas(self) -> dict[str, Tres]:
        todas = self.e.bolsas.items()
        suyas = [menos(mas(x.distancia, x.comision), x.estudio) for x in self.negocios]
        cargo = las_tres({n: b.cargo for n, b in todas})
        return {
            "ejecucion": mas(*suyas),
            "financiacion": (max(CERO, self.financiacion),) * 3,
            "cargo": menos(cargo, las_tres({n: b.cargo_estudio for n, b in todas})),
            "conversiones": las_tres({n: b.convertido for n, b in todas}),
        }

    def demora(self) -> Tres | None:
        suyas = list(self.demoras)
        for s, dia, q, medio in self.pendientes:
            abre = self.de.aperturas.get((s, dia))
            if abre is None:
                return None
            suyas.append((q * (medio - abre),) * 3)
        return mas(*suyas)

    def balance(self, hasta: datetime) -> dict[str, Any]:
        parte = D((hasta - self.hora) // timedelta(microseconds=1)) / 3_600_000_000
        suyas = self.e.bolsas.items()
        return con_puntos({
            "hasta": hasta,
            "valor": las_tres({n: b.vale for n, b in suyas}),
            "exceso": mas(*self.partidas().values()),
            "k": las_tres({n: (b.horas + b.vale * parte) / 8760 for n, b in suyas}),
            "demora": self.demora(),
            "acotan": self.acotan,
        })  # fmt: skip

    def ahora(self, hora: datetime) -> dict[str, Any]:
        """Up to now, or up to its end. The opening of a day may have come after it."""
        if self.final is None:
            return self.balance(hora)
        return con_puntos(self.final | {"demora": self.demora()})

    def _mira_las_paradas(
        self, t: datetime, valor: Tres | None, garantia: Tres | None, mantener: Decimal, *,
        en_punto: bool,
    ) -> None:  # fmt: skip
        """The first stop and the second one, which are looked at in every toma."""
        if self.nombre == "cartera" and valor is not None:
            if en_punto:
                a, b, c = (max(x) for x in zip(self.mayor, valor, strict=True))
                self.mayor = (a, b, c)
            hasta = [self.n.cae * x for x in self.mayor]
            self.de.miradas.append(self.de.mirada(
                t, 1, "el valor de la cuenta", TODAS, valor[0] <= hasta[0], valor[2] <= hasta[1],
                valor[1] > hasta[2], valor, hasta[0], acotan=self.acotan,
            ))  # fmt: skip
        if garantia is not None:
            testigo = self.nombre == "testigo"
            de = "la pareja testigo" if testigo else "la cartera"
            self.de.miradas.append(self.de.mirada(
                t, 2, f"la garantía de {de}", ["P"] if testigo else TODAS, garantia[0] < mantener,
                garantia[2] < mantener, garantia[1] >= mantener, garantia, mantener,
                acotan=self.acotan,
            ))  # fmt: skip

    def del_resumen(self) -> dict[str, Any]:
        """Its part of ``resumen.json``."""
        mercados: dict[str, Any] = {}
        for x in sorted(self.negocios, key=lambda x: x.mercado):
            campos = ("a_medio", "distancia", "comision", "estudio")
            suyo = mercados.setdefault(x.mercado, {"operaciones": 0} | dict.fromkeys(campos, CERO))
            suyo["operaciones"] += 1
            for campo in campos:
                suyo[campo] += getattr(x, campo)[0]
        ceros = {t.date().isoformat(): v for t, en_punto, v, *_ in self.valores
                 if en_punto and t.hour == 0}  # fmt: skip
        return self.ahora(self.t) | {
            "capital": self.n.capital, "partidas": self.partidas(), "mercados": mercados,
            "lo_mas_cerca": self._lo_mas_cerca(), "supuesto": self.supuesto,
            "financiacion": self.financiacion, "vueltas": self.vueltas,
            "de_un_dia_a_otro": _cambio(ceros), "dudas": self.dudas, "a_las_cero": ceros,
        }  # fmt: skip

    def _lo_mas_cerca(self) -> dict[str, Decimal | None]:
        mayor, queda, veces = self.n.capital, [], []
        for _, en_punto, valor, garantia, mantener in self.valores:
            mayor = max(mayor, valor) if en_punto else mayor
            queda.append(valor / mayor)
            if garantia is not None and mantener:
                veces.append(garantia[0] / mantener)
        return {"valor": min(queda, default=None), "garantia": min(veces, default=None)}


AL_ACABAR: Final = frozenset({"vence", "duda", "retira", "retira_monedas"})  # an hour
EN_UNA_TOMA: Final = frozenset({
    "retira", "orden", "abre", "encadena", "vende", "cierra", "rechaza", "duda", "valora",
})  # fmt: skip


def con_puntos(b: dict[str, Any]) -> dict[str, Any]:
    """The excess in points a year, by itself and with what the delay has cost."""

    def puntos(x: Tres | None) -> Tres | None:
        y = None if x is None else entre(x, b["k"])
        return None if y is None else (100 * y[0], 100 * y[1], 100 * y[2])

    con = None if b["demora"] is None else mas(b["exceso"], b["demora"])
    return b | {"puntos": puntos(b["exceso"]), "puntos_con_demora": puntos(con)}


def _signo(x: Decimal) -> int:
    return (x > 0) - (x < 0)


def _al_paso(x: Decimal, decimales: int) -> Decimal:
    """Without what the contract does not admit."""
    return D(int(x.scaleb(decimales))).scaleb(-decimales)


def _suma(x: Decimal | None, y: Decimal | None) -> Decimal | None:
    return None if x is None or y is None else x + y


def _cerrar(libro: Oferta | None, tiene: Decimal) -> Decimal | None:
    """The money of closing it against a book, as far as it takes."""
    if not tiene:
        return CERO
    if libro is None or libro.hay(-_signo(tiene), None) < abs(tiene):
        return None
    return libro.cuesta(-_signo(tiene), abs(tiene), None)


def _tabla(contrato: Mapping[str, Any]) -> list[Tres]:
    dicho: Any = contrato.get("marginSchedules")
    for campo in ("europa", "retail"):
        dicho = dicho.get(campo) if isinstance(dicho, dict) else None
    filas = []
    for x in dicho if isinstance(dicho, list) else []:
        x = x if isinstance(x, dict) else {}
        desde = cifra(x.get("numNonContractUnits"))
        abrir, mantener = positiva(x.get("initialMargin")), positiva(x.get("maintenanceMargin"))
        if desde is None or abrir is None or mantener is None:
            return []
        filas.append((desde, abrir, mantener))
    return sorted(filas)


def _vence(contrato: str) -> datetime:
    aa, mm, dd = re.fullmatch(r"FF_\w+_(\d\d)(\d\d)(\d\d)", contrato).groups()  # type: ignore[union-attr]
    return datetime(2000 + int(aa), int(mm), int(dd), 8, tzinfo=UTC)


def _cambio(ceros: Mapping[str, Decimal]) -> dict[str, Any] | None:
    """From one midnight to the next."""
    suben = []
    for dia, valor in ceros.items():
        ayer = (date.fromisoformat(dia) - DIA).isoformat()
        if ayer in ceros:
            suben.append(valor - ceros[ayer])
    n = len(suben)
    if n < 2:
        return None
    media = sum(suben, CERO) / n
    cuadrados = sum((x * x for x in suben), CERO) - n * media * media
    return {"dias": n, "media": media, "error": (max(CERO, cuadrados) / (n - 1) / n).sqrt()}


# Both of them.


TODAS: Final = ["A", "C", "P"]


class Comprobador:
    """Both books at once, with the clock: each hour that ends, and each toma."""

    def __init__(self, capturas: Path, salida: Path, raiz: Path = RAIZ):
        self.numeros = Numeros(raiz / "config" / "sombra" / "cartera66.json")
        declarado = json.loads((raiz / "config" / "sombra" / "declaraciones.json").read_bytes())
        self.oficiales = {s: D(x["precio"]) for s, x in declarado["entregas"].items()}
        self.sexta = declarado["parada_6"]
        self.capturas = lineas(capturas)
        self.resumen = json.loads((salida / "resumen.json").read_bytes())
        exige(len(self.resumen["huellas"]) == 3, "el resumen no dice de qué libros sale")
        for nombre, huella in self.resumen["huellas"].items():
            suya = hashlib.sha256((salida / nombre).read_bytes()).hexdigest()
            exige(suya == huella, f"{nombre}: no es el del resumen")
        self.arranque = self.hora = momento(self.resumen["arranque"])
        hasta = self.resumen["hasta"]
        self.hasta = None if hasta is None else momento(hasta)
        self.aperturas: dict[tuple[str, str], Decimal] = {}
        self.entregas: list[dict[str, Any]] = []
        self.tomas: dict[str, dict[str, Any]] = {}
        self.miradas: list[dict[str, Any]] = []  # those of now
        self.dudosas: dict[tuple[int, str], dict[str, Any]] = {}  # the first one of each
        self.paradas: list[dict[str, Any]] = []
        self.cortado = ""
        self.revisadas = 0
        self.cuentas = []
        for nombre in ("cartera", "testigo"):
            texto = gzip.decompress((salida / f"{nombre}.jsonl.gz").read_bytes())
            apuntes = [json.loads(x) for x in texto.splitlines()]
            exige(apuntes, f"{nombre}: el libro está vacío")
            self.cuentas.append(Repaso(nombre, apuntes, self))

    # The clock.

    @property
    def vivas(self) -> list[Repaso]:
        return [c for c in self.cuentas if c.final is None]

    @property
    def acabado(self) -> bool:
        return bool(self.paradas or self.cortado or not self.vivas)

    def comprueba(self) -> str:
        """All of it. Returns how much there was."""
        for linea in self.capturas:
            if self.hasta is not None and linea["t"] >= self.hasta:
                break
            foto = abre(linea)
            suyas = self.tomas.setdefault(foto.clase, {"cuantas": 0, "primera": foto.de})
            suyas |= {"cuantas": suyas["cuantas"] + 1, "ultima": foto.de}
            if foto.de >= self.arranque:
                self._pasan_las_horas(foto.de)
            if not self.acabado:
                self._mira_la_toma(foto)
            self._aprende_aperturas(foto)
        if self.hasta is not None:
            self._pasan_las_horas(self.hasta)
        if not self.acabado:
            self._revisa_si_toca()
        elif not self.vivas and not self.paradas:
            self._revisa(self.numeros.revisiones[-1])
        for c in self.cuentas:
            exige(not c.hay_mas(), f"{c.nombre}: sobran apuntes desde el {c.i}")
        self._compara_el_resumen()
        cuantas = sum(x["cuantas"] for x in self.tomas.values())
        return f"{cuantas} tomas y {sum(len(c.apuntes) for c in self.cuentas)} apuntes"

    def _pasan_las_horas(self, hasta: datetime) -> None:
        while self.hora + HORA <= hasta and not self.acabado:
            self._revisa_si_toca()
            if self.acabado:
                return
            self.hora += HORA
            for c in self.vivas:
                c.acaba_la_hora()
            if self.sexta and self.hora >= momento(f"{self.sexta['desde']}T00:00:00Z"):
                self.paradas.append(
                    self.mirada(self.hora, 6, self.sexta["que"], TODAS, True, True, False, None,
                                CERO, acotan=True)
                )  # fmt: skip

    def _mira_la_toma(self, foto: Foto) -> None:
        en_punto = foto.clase == "horaria" and foto.de == self.hora
        if not en_punto:
            self._revisa_si_toca()
        for c in self.vivas:
            c.aprende(foto)
        if foto.de < self.arranque:
            return
        self.miradas = []
        for c in self.vivas:
            c.pasa(foto)
        self._juzga(self.miradas)
        if en_punto and not self.acabado:
            self._revisa_si_toca()

    # The stops.

    def mirada(
        self, t: datetime, parada: int, que: str, piezas: list[str], pasa: bool, segura: bool,
        descartada: bool, cifra: Tres | None, limite: Decimal, *, acotan: bool,
    ) -> dict[str, Any]:  # fmt: skip
        """One of them, as the summary tells it."""
        como = "dudosa"
        if acotan and (segura or descartada):
            como = "segura" if segura else "descartada"
        return {"t": t, "parada": parada, "piezas": piezas, "que": que, "pasa": pasa,
                "como": como, "cifra": cifra, "limite": limite}  # fmt: skip

    def _juzga(self, miradas: Iterable[dict[str, Any]]) -> None:
        for x in miradas:
            if x["como"] == "dudosa":
                self.dudosas.setdefault((x["parada"], x["que"]), x)
            if x["pasa"]:
                self.paradas.append(x)

    def _revisa_si_toca(self) -> None:
        """After the toma of 00:00 of its day, or before anything else if it did not come."""
        suyas = [r for r in self.numeros.revisiones[:-1] if r > self.arranque][self.revisadas :]
        if suyas and suyas[0] == self.hora:
            self._revisa(self.hora)

    def _revisa(self, dia: datetime) -> None:
        donde, todas = f"revisión del {dia.date()}", self.resumen["revisiones"]
        exige(self.revisadas < len(todas), f"{donde}: no está")
        dice = todas[self.revisadas]
        self.revisadas += 1
        ahora = {c.nombre: c.ahora(self.hora) for c in self.cuentas}
        ahora["testigo"] = self.cuentas[1].final or ahora["testigo"]
        miradas = [*self._terceras(dice, donde), *self._cuartas(), self._quinta(ahora["cartera"])]
        compara(donde, {"dia": dia.date()} | ahora | {"miradas": miradas}, dice)
        self._juzga(miradas)
        if self.revisadas == len(todas):
            self.cortado = self.resumen["cortado"]

    def _terceras(self, dice: Mapping[str, Any], donde: str) -> list[dict[str, Any]]:
        """Its figure comes from what was decided. Here, only that there is one of each piece that
        has ordered something, and that it says what its figure does."""
        suyas = [x for x in dice["miradas"] if x["parada"] == 3]
        piezas = [p for p in ("A", "C") if [p] in [x["piezas"] for x in suyas]]
        bien = len(piezas) == len(suyas) and self.cuentas[0].ordenan <= {*piezas}
        exige(bien, f"{donde}: falta o sobra una parada 3")
        for p, x in zip(piezas, suyas, strict=True):
            que = f"lo hecho de lo decidido en {p}"
            cifra = self.numeros.hecho if x["cifra"] is None else D(x["cifra"]["centro"])
            pasa, acotan = cifra < self.numeros.hecho, self.cuentas[0].acotan
            sale = self.mirada(self.hora, 3, que, [p], pasa, pasa, not pasa, (cifra,) * 3,
                               self.numeros.hecho, acotan=acotan)  # fmt: skip
            compara(f"{donde}, {que}", sale, x)
        return suyas

    def _cuartas(self) -> Iterator[dict[str, Any]]:
        """What each side has cost in each market. Those of the forced pair count for its two."""
        cartera, testigo = self.cuentas
        for mercado, limite in self.numeros.caro.items():
            suya = mercado == "perpetuo"
            de = [cartera] if suya else [cartera, testigo]
            suyos = [x for c in de for x in c.negocios if x.mercado == mercado]
            if not suyos:
                continue
            cuesta = mas(*(mas(x.distancia, x.comision) for x in suyos))
            dinero = mas(*(x.a_medio for x in suyos))
            yield self._cociente(
                4, f"el coste por lado: {mercado}", ["A", "C"] if suya else ["P"], cuesta, dinero,
                limite, acotan=all(c.acotan for c in de),
            )  # fmt: skip

    def _quinta(self, ahora: Mapping[str, Any]) -> dict[str, Any]:
        cartera = self.cuentas[0]
        cien = mas(*[ahora["exceso"]] * 100)
        return self._cociente(5, "el exceso de coste", TODAS, cien, ahora["k"],
                              self.numeros.exceso,
                              acotan=cartera.acotan and not cartera.seca())  # fmt: skip

    def _cociente(
        self, parada: int, que: str, piezas: list[str], arriba: Tres, abajo: Tres, limite: Decimal,
        *, acotan: bool,
    ) -> dict[str, Any]:  # fmt: skip
        """A stop that is above its limit. Without a bound below, the centre decides, and there is
        no figure."""
        x = entre(arriba, abajo)
        if x is None:
            centro = arriba[0] / abajo[0] if abajo[0] > 0 else CERO
            return self.mirada(self.hora, parada, que, piezas, centro > limite, False, False, None,
                               limite, acotan=False)  # fmt: skip
        return self.mirada(self.hora, parada, que, piezas, x[0] > limite, x[1] > limite,
                           x[2] <= limite, x, limite, acotan=acotan)  # fmt: skip

    # What is looked for further on.

    @functools.cache  # noqa: B019 — one object for each run
    def entrega(self, moneda: str, vence: datetime) -> tuple[Tres | None, bool]:
        """Between the mean of the lowest and that of the highest of the thirty minutes before."""
        minutos: dict[datetime, tuple[Decimal, Decimal]] = {}
        fin = vence + DIA + timedelta(minutes=20)
        for linea in self.capturas:
            if linea["fuente"] != "horaria" or linea["de"] < vence:
                continue
            if linea["t"] >= min(fin, self.hasta or fin):
                break
            for s, t, x in abre(linea).velas("spot", "1m"):
                menor, mayor = positiva(x.get("low")), positiva(x.get("high"))
                if s.startswith(f"FF_{moneda}USD_") and menor and mayor and menor <= mayor:
                    minutos.setdefault(t, (menor, mayor))
        suyos = [x for t, x in minutos.items() if timedelta(0) < vence - t <= HORA / 2]
        if not suyos:
            return None, False
        menor, mayor = (sum(x, CERO) / len(suyos) for x in zip(*suyos, strict=True))
        return ((menor + mayor) / 2, menor, mayor), len(suyos) == 30

    def _aprende_aperturas(self, foto: Foto) -> None:
        """Of each day in which something was due, the first one that is seen after it was done."""
        if foto.clase != "diaria":
            return
        faltan = {(s, dia) for c in self.cuentas for s, dia, *_ in c.pendientes}
        faltan -= self.aperturas.keys()
        for s, t, x in foto.velas("trade", "1d"):
            abre_a, cierra, volumen = (
                f(x.get(y)) for f, y in ((positiva, "open"), (positiva, "close"), (cifra, "volume"))
            )
            clave = (s, t.date().isoformat())
            if clave in faltan and abre_a and cierra and volumen is not None and volumen >= 0:
                self.aperturas[clave] = abre_a

    def _compara_el_resumen(self) -> None:
        aperturas = [
            {"contrato": s, "dia": dia, "abre": x} for (s, dia), x in sorted(self.aperturas.items())
        ]
        sale = {
            "tomas": self.tomas,
            "cuentas": {c.nombre: c.del_resumen() for c in self.cuentas},
            "acabado": self.acabado,
            "cortado": self.cortado,
            "paradas": self.paradas,
            "dudosas": [*self.dudosas.values()],
            "entregas": self.entregas,
            "aperturas": aperturas,
        }
        for campo, x in sale.items():
            compara(f"resumen, {campo}", x, self.resumen[campo])
        exige(self.revisadas == len(self.resumen["revisiones"]), "resumen: sobran revisiones")


def cuadra(capturas: Path, salida: Path, raiz: Path = RAIZ) -> str:
    """Says how much there was, or stops with the first thing that is not the same. What is not
    understood is not the same either."""
    try:
        with localcontext(CIFRAS):
            return Comprobador(capturas, salida, raiz).comprueba()
    except (ArithmeticError, LookupError, TypeError, ValueError, OSError, EOFError,
            AttributeError, zlib.error) as error:  # fmt: skip
        raise NoCuadra(f"no se entiende: {type(error).__name__}: {error}") from error


def main() -> int:
    opciones = argparse.ArgumentParser(prog="kbot.sombra.cuadra")
    opciones.add_argument("--capturas", type=Path, required=True)
    opciones.add_argument("--salida", type=Path, required=True)
    a = opciones.parse_args()
    try:
        print(f"Cuadra: {cuadra(a.capturas, a.salida)}.")
    except NoCuadra as error:
        print(f"NO CUADRA. {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
