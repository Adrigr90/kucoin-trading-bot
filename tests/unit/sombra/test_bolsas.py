"""Whatever the real deliveries were inside their intervals, the account is between its two
purses of outside (``02`` §12.9.6 and §12.9.10: SB8c). The program itself is run again with other
deliveries and the same operations: while there is no doubt, all of them are told the same, and they
are in between.

    python -m tests.unit.sombra.test_bolsas <first seed> <how many>"""

from __future__ import annotations

import random
import sys
from collections import Counter
from datetime import date
from decimal import Decimal, localcontext

import pytest

from kbot.sombra.cuenta import CONTEXTO, MONEDAS, Cuenta, Entrega, Oferta, suma
from kbot.sombra.toma import Libro
from tests.unit.sombra.apoyo import HORA, MINUTO, utc

D = Decimal
T0 = utc(2027, 1, 18)
DIA = date(2027, 1, 18)
PERPETUOS = ("PF_XBTUSD", "PF_ETHUSD", "PF_SOLUSD")
VENCEN = ("270326", "270625", "270924", "271231")
NADA = D("1e-32")  # what fifty digits lose


class Azar:
    """A market in which the book has nothing to do with the index."""

    def __init__(self, semilla: int):
        self.r = random.Random(semilla)
        self.vaiven = self.r.choice([0.002, 0.02, 0.06])
        self.raro = self.r.random() < 0.5
        self.corto = self.r.choice([0.0, 0.0, 0.15])
        self.indices = {"XBT": D(100), "ETH": D(10)}
        self.sol = D(5)

    def n(self, menor: float, mayor: float) -> Decimal:
        return D(str(round(self.r.uniform(menor, mayor), 7)))

    def pasa(self) -> None:
        for m in MONEDAS:
            self.indices[m] *= max(D("0.3"), 1 + D(str(round(self.r.gauss(0, self.vaiven), 7))))
        self.sol *= max(D("0.3"), 1 + D(str(round(self.r.gauss(0, 2 * self.vaiven), 7))))

    def marcas(self) -> dict[str, Decimal]:
        salida = {"PF_SOLUSD": self.sol}
        for m in MONEDAS:
            salida[f"PF_{m}USD"] = self.indices[m] * self.n(0.995, 1.005)
            for v in VENCEN:
                salida[f"FF_{m}USD_{v}"] = self.indices[m] * self.n(0.97, 1.03)
        return salida

    def libro(self, precio: Decimal, dinero: int = 10**6, *, lejos: bool = True) -> Libro:
        """Of several prices, sometimes without room for everything."""
        medio = precio * (self.n(0.5, 2) if lejos and self.raro else 1)
        lados = []
        for signo in (-1, 1):
            tramos, p = [], medio
            for _ in range(self.r.choice([1, 2, 4])):
                p *= 1 + signo * self.n(0.0001, 0.004)
                hay = dinero * self.r.random() * self.r.choice([0.0003, 0.003, 1])
                tramos.append((p, D(str(round(hay, 2))) / medio))
            if self.r.random() >= self.corto:
                tramos.append((p * (1 + signo * D("0.0001")), D(10) ** 9))
            lados.append(tuple(tramos))
        return Libro(*lados, T0, T0)


def cifras(c: Cuenta, *, todas: bool):
    """What is said of an account: of each thing, what it is and its two ends."""
    salida = {m: c.entre(lambda b, m=m: b.monedas[m]) for m in MONEDAS} | {
        "usd": c.entre(lambda b: b.usd),
        "garantia": c.entre(c._garantia),
        "cargo": c.entre(lambda b: b.cargo),
        "falta": c.entre(lambda b: b.falta),
    }
    if todas:
        contado = [x.coste for x in c.operaciones if x.mercado == "contado"]
        salida |= {
            "demora": suma(c.demoras),
            "k": c.k(c.hora),
            "gasto del contado": suma(x.distancia + x.comision for x in contado),
            "dinero del contado": suma(x.a_medio for x in contado),
            "pagado del contado": suma(x.pagado for x in contado),
        }
        if not c.sin_cota:
            salida |= {"s": c.exceso, "conversion": c.entre(lambda b: b.conversion)}
    return salida


def recorrido(semilla: int, cuenta_: Counter) -> None:
    az = Azar(semilla)
    r, capital = az.r, D(10000)
    una, sola = Cuenta("una", capital, T0), Cuenta("sola", capital, T0)
    otras = [Cuenta(f"otra {i}", capital, T0) for i in range(4)]
    todas = [una, sola, *otras]
    tabla = {s: ((D(0), D("0.1"), D("0.05")),) for s in az.marcas()}
    for c in todas:
        c.niveles = tabla
    vence = dict.fromkeys(MONEDAS, 0)
    quedan = r.choice([30, 60, 120])
    grande, tasa = r.choice([300, 9000, 25000]), r.choice([0.0005, 0.01, 0.05])

    def haz(que, *args, solo=None):
        """The same to all of them: what is answered has to be the same, if it was not in doubt."""
        dicen = [getattr(c, que)(*args) for c in todas if solo is None or solo(c)]
        if solo is None:
            assert dicen[1] == dicen[0], "what the centre is told does not look outside"
            assert not una.acotan or all(x == dicen[0] for x in dicen), (que, dicen)
        mira()
        return dicen[0]

    def mira(*, todas_=False):
        de_una, de_sola = cifras(una, todas=todas_), cifras(sola, todas=todas_)
        for que, x in de_una.items():
            if que in de_sola:
                assert x.centro == de_sola[que].centro, que
        if not una.acotan:
            todas[2:] = []  # from now on the others are other accounts
            return
        cuenta_["instantes"] += 1
        separadas = de_una["usd"].menor < de_una["usd"].mayor
        cuenta_["con los dólares separados"] += separadas
        cuenta_["y las monedas"] += separadas and any(
            de_una[m].menor < de_una[m].mayor for m in MONEDAS
        )
        for c in otras:
            suyas = cifras(c, todas=todas_)
            for que, x in de_una.items():
                if que in suyas:
                    ancho = NADA * (1 + abs(x.menor) + abs(x.mayor))
                    assert x.menor - ancho <= suyas[que].centro <= x.mayor + ancho, (que, c.nombre)

    for h in range(quedan):
        hora = T0 + h * HORA
        az.pasa()
        for m in MONEDAS:
            pareja = una.parejas.get(m)
            if pareja and pareja.contrato in una.futuros and r.random() < 0.08:
                centro = az.indices[m] * az.n(0.98, 1.02)
                lado = centro * az.n(0, r.choice([0.0005, 0.003, 0.03]))
                for c in todas:
                    x = centro
                    if c in otras:
                        x += lado * r.choice([-1, 1, az.n(-1, 1)])
                    mitad = lado if c is una else 0
                    c.vence(hora, m, Entrega(x, x - mitad, x + mitad, cubierta=True))
                cuenta_["vencimientos"] += 1
                mira()
        marcas = az.marcas()
        haz("sabe", "una", marcas, dict(az.indices))
        haz("empieza_la_hora", {s: p * az.n(-tasa, tasa) for s, p in marcas.items()})
        t = hora + 5 * MINUTO
        for _ in range(r.choice([0, 0, 1, 3])):
            s = r.choice(PERPETUOS)
            b = az.libro(marcas[s], lejos=False)
            q = az.n(-grande, grande) / marcas[s]
            ofertas = iter([Oferta(b) for _ in todas])
            pieza = r.choice("AC")
            dicen = [
                c.opera(t, pieza, s, o, q, DIA, q) for c, o in zip(todas, ofertas, strict=True)
            ]
            assert dicen[1] == dicen[0]
            assert not una.acotan or len(set(dicen)) == 1, dicen
            mira()
        t = hora + 20 * MINUTO
        for m in MONEDAS:
            contado = az.libro(az.indices[m], 3 * 10**6)
            if una.libre(m) and r.random() < 0.3:
                vence[m] += 1
                s = f"FF_{m}USD_{VENCEN[vence[m] % 4]}"
                q = D(round(4500 * r.choice([1, 1, r.random()]) / float(contado.medio), 4))
                if q and haz("abre_pareja", t, m, s, q, contado, az.libro(marcas[s], lejos=False)):
                    cuenta_["abiertas"] += 1
            elif m in una.sin_cubrir:
                if not una.libre(m) and r.random() < 0.5:
                    vence[m] += 1
                    s = f"FF_{m}USD_{VENCEN[vence[m] % 4]}"
                    tiene = float(una.bolsas["centro"].monedas[m])
                    q = D(
                        round(tiene * r.choice([1, r.uniform(0.5, 1.5), r.uniform(0.99, 1.01)]), 4)
                    )
                    futuro = az.libro(marcas[s], lejos=False)
                    if q and haz("encadena", t, m, s, q, contado, futuro):
                        cuenta_["encadenadas"] += 1
                        continue
                haz("vende_monedas", t, m, contado, solo=lambda c, m=m: m in c.sin_cubrir)
                cuenta_["ventas"] += 1
        libros = {m: az.libro(az.indices[m], 10**8) for m in MONEDAS}
        futuros = {s: az.libro(p, 10**8, lejos=False) for s, p in marcas.items()}
        valen = [
            c.valora(t, marcas, az.indices, libros, futuros, en_punto=True).valor for c in todas
        ]
        if None not in valen:
            assert valen[0].centro == valen[1].centro
            for x in valen[2:] if una.acotan else ():  # to look at it can be in doubt too
                ancho = NADA * abs(valen[0].mayor)
                assert valen[0].menor - ancho <= x.centro <= valen[0].mayor + ancho
        for c in todas:
            c.acaba_la_hora()
        mira(todas_=h % 7 == 0 or h == quedan - 1)
    cuenta_["recorridos"] += 1
    for _, porque in una.dudas[:1]:
        cuenta_["en duda: " + porque.split(": ")[-1][:50].rstrip("0123456789.")] += 1
    cuenta_["que acaban acotados"] += una.acotan
    cuenta_["con la baja sin monedas"] += una.sin_cota
    cuenta_["con conversiones"] += una.bolsas["centro"].conversion > 0


@pytest.mark.parametrize("semilla", range(20))
def test_any_mix_of_deliveries_is_between_the_two_outside(semilla):
    with localcontext(CONTEXTO):
        recorrido(semilla, Counter())


if __name__ == "__main__":
    total: Counter = Counter()
    desde, cuantos = map(int, sys.argv[1:3])
    for i in range(desde, desde + cuantos):
        try:
            with localcontext(CONTEXTO):
                recorrido(i, total)
        except BaseException:
            print("semilla", i, flush=True)
            raise
    for cosa, n in sorted(total.items()):
        print(f"{n:8d} {cosa}")
