"""What the limit of work of a result costs in time (02 §7.2.12, point 13, and §7.5.19).

Usage, from the repository root or from a copy of ``src`` and ``tools``:

    python -m tools.medir_trabajo [--limites 2500 5000 10000]

The limit counts events played, never time. This says how long an event takes in this machine,
with made-up lives of a Futures contract, and how long a result takes until its work runs out. It
connects to nothing and writes nothing.
- ``dudas``: every minute of the life is in doubt, and its candle says that the stop was crossed:
  some worlds for each one. It is the dearest life there is for its events.
- ``cobros``: a life with a funding in each minute and nothing in doubt: only the line.
"""

from __future__ import annotations

import argparse
import platform
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import ClassVar, Final

from kbot.ledger.book import Book, aplicar
from kbot.ledger.events import Apertura, Reserva
from kbot.sim import alternativas
from kbot.sim.libros import LibroRecibido
from kbot.sim.lote import Comision, Futuros, Libro, Nivel
from kbot.sim.motor import Mercado, Plan, TasaFunding, ValorMark
from kbot.sim.ordenes import Operacion
from kbot.sim.posicion import Posicion
from kbot.sim.resultado import Series
from kbot.sim.tiempos import Tiempos
from kbot.sim.trabajo import SinTrabajo, Trabajo
from kbot.sim.ventanas import MinutoLast

T0: Final = datetime(2026, 12, 11, 12, tzinfo=UTC)
S: Final = timedelta(seconds=1)
MIN: Final = timedelta(minutes=1)
TIEMPOS: Final = Tiempos(L=2 * S, V=20 * S, lam=S / 5, c=S / 2, delta=S, ejecucion=10 * S)
Q: Final = S / 10
RAMAS: Final = 24
SIN_LIMITE: Final = 10**9


class _Contado(Trabajo):
    """The work of a result, to read it afterwards."""

    todos: ClassVar[list[_Contado]] = []

    def __post_init__(self) -> None:
        super().__post_init__()
        self.todos.append(self)


def _vida(minutos: int, cobros: int) -> tuple[Posicion, Plan, Mercado, datetime]:
    """A long of two contracts from T0, which its stop closes after so many minutes."""
    fin = T0 + (minutos + 2) * MIN
    precios = [(T0 + k * MIN + 5 * S, D(100)) for k in range(minutos + 2)] + [(fin - 20 * S, D(94))]
    tks = [T0 + (k + 1) * (minutos + 1) * MIN // (cobros + 1) for k in range(cobros)]
    segundos = int((fin - T0) / S) + 30
    nivel = (Nivel(D(99), D(50)),), (Nivel(D(100), D(50)),)
    mercado = Mercado(
        operaciones=tuple(
            Operacion(t, p, n, t + 2 * S, t + 2 * S) for n, (t, p) in enumerate(precios, 1)
        ),
        marks=tuple(ValorMark(t, D(100), t + 2 * S) for t in tks),
        libros=tuple(
            LibroRecibido(Libro(f"C{k}", *nivel), T0 + k * S, True) for k in range(0, segundos, 10)
        ),
        pruebas_libro=tuple(T0 + k * S for k in range(segundos)),
        funding=tuple(TasaFunding(t, D("0.0001"), t + 2 * S) for t in tks),
    )
    libro = Book()
    for evento in (
        Apertura(T0, "apertura", D(10000)),
        Reserva(T0, "reserva", "o1", "p", D(1000)),
    ):
        libro = aplicar(libro, replace(evento, event_id=f"t:{evento.key}"))[1]
    plan = Plan(
        entrada="o1",
        stop_id="s1",
        t_d=T0 + S,
        aprobada=D(2),
        reservada=D(1000),
        stop=D(95),
        comision=Comision(D(0), "conjunto:medida"),
        objetivo_id="t1",
        objetivo=D(110),
        r_mod=D("0.0012"),
    )
    return Posicion("p", Futuros("TESTUSDTM", D(1)), 1, libro), plan, mercado, fin + 20 * S


def _mide(que: str, minutos: int, cobros: int, dudosos: bool, limite: int) -> None:
    posicion, plan, mercado, hasta = _vida(minutos, cobros)
    last = {
        T0 + k * MIN: MinutoLast(
            "discrepante", None, (D(100), D(94)), (D("100.5"), D(101))
        )
        for k in range(1, minutos + 1)
        if dudosos
    }  # fmt: skip
    antes = time.perf_counter()
    try:
        hechos = alternativas.mundos(
            posicion, plan, mercado, TIEMPOS, Q, hasta, RAMAS, Series(last, {}), limite
        )
        dice = f"{len(hechos.mundos)} worlds" + (f" ({hechos.falta})" if hechos.falta else "")
    except SinTrabajo:
        dice = "no result"
    tarda = time.perf_counter() - antes
    n = _Contado.todos[-1].hecho
    print(
        f"{que} | {minutos} min | {cobros} T_k | {dice} | {n} events | {tarda:.2f} s"
        f" | {tarda / n * 1000:.2f} ms per event",
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--limites", type=int, nargs="*", default=[2500, 5000])
    args = parser.parse_args(argv)
    alternativas.Trabajo = _Contado  # type: ignore[misc]
    print(platform.machine(), "Python", platform.python_version())
    for minutos in (5, 20):
        for cobros in (0, 3):
            _mide("dudas", minutos, cobros, True, SIN_LIMITE)
    for cobros in (10, 90, 270):
        _mide("cobros", cobros, cobros, False, SIN_LIMITE)
    for limite in args.limites:
        _mide(f"dudas, limit {limite}", 24 * 60, 3, True, limite)
        _mide(f"cobros, limit {limite}", limite, limite, False, limite)
    return 0


if __name__ == "__main__":
    sys.exit(main())
