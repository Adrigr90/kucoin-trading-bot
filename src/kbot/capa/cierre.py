"""The end of a life (``02`` §7.2.7, §7.2.12 and §7.5.18): its result is classified with the
evidence of all its windows and its books, and then its instrument and its feed are released.

**The branch that is classified is the one booked,** with its corrections: its result is what is
retained. A revision ``conservada`` leaves a better line that is not booked, and the statistics do
not take it.

**A result without a bound is not classified** (§7.6.6): the bound may come, and what is retained
never improves. It is once the owner gives it up (``renuncia``).

**The state of a book is that of the 10 s interval where it is used** (§7.2.5): the one of each
``t_x`` of every line and branch that was simulated. A book whose use is not known, because the
engine only gives its name, answers for every interval in which it was in force."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.caso import Vida, grupo
from kbot.capa.repeticion import Alimento
from kbot.capa.riesgo import canonico, huella
from kbot.market.depth import SLOT_SECONDS, slot_start
from kbot.market.store import slot_states
from kbot.sim.clasificador import (
    Clasificacion,
    Criterio,
    Criterios,
    Estado,
    Rama,
    clasificar,
)
from kbot.sim.libros import ultimo_libro
from kbot.sim.motor import Asentado, Simulacion
from kbot.sim.posicion import Posicion, SalidaMercado
from kbot.sim.ramas import Resolucion
from kbot.sim.resultado import Dependencia, Evaluacion, Series, SinClasificar
from kbot.sim.vivo import Caso, Paso
from kbot.sim.vivo import clasificar as evaluar

VERSION: Final = "f5e5b"
SLOT: Final = timedelta(seconds=SLOT_SECONDS)
VALIDA: Final = "valida"

ANTERIOR: Final = """
SELECT revision, classification
FROM trading.sim_classifications
WHERE result_id = %s
ORDER BY seq DESC
LIMIT 1
"""


def _usos(paso: Paso, alimento: Alimento, t_x: datetime) -> dict[str, set[datetime]]:
    """When each book is used, in all the lines and branches that were simulated."""
    uses: dict[str, set[datetime]] = {}
    entry = ultimo_libro(alimento.mercado.libros, t_x)
    if entry is not None:
        uses[entry.libro.book_id] = {t_x}
    lines: Iterable[Simulacion] = (paso.linea, *(m.linea for m in paso.mundos.mundos))
    for line in lines:
        for life in line.vidas:
            for a in life.asentados:
                for p in a.partes:
                    s = p.suceso
                    if isinstance(s, SalidaMercado) and s.libro is not None:
                        uses.setdefault(s.libro.book_id, set()).add(s.instante)
    return uses


def ranuras(caso: Caso, alimento: Alimento, paso: Paso) -> dict[str, set[datetime]]:
    """The 10 s intervals that each book of the result answers for."""
    uses = _usos(paso, alimento, caso.plan.t_d + caso.tiempos.lam)
    books = alimento.mercado.libros
    slots: dict[str, set[datetime]] = {}
    for name in paso.libros | uses.keys():
        if name in uses:
            slots[name] = {slot_start(at) for at in uses[name]}
            continue
        n = next(i for i, b in enumerate(books) if b.libro.book_id == name)
        end = books[n + 1].disponible_en if n + 1 < len(books) else alimento.corte.hasta
        first = slot_start(books[n].disponible_en)
        count = (slot_start(end) - first) // SLOT
        slots[name] = {first + k * SLOT for k in range(count + 1)}
    return slots


def intervalos(
    conn: psycopg.Connection, vida: Vida, alimento: Alimento, paso: Paso
) -> dict[str, str | None]:
    """The terminal state of each book that the result rests on: ``valida`` only if all its
    intervals are; None while any of them is not closed."""
    slots = ranuras(vida.caso, alimento, paso)
    wanted = [s for found in slots.values() for s in found]
    if not wanted:
        return {}
    states = slot_states(conn, *vida.par, alimento.nivel, min(wanted), max(wanted) + SLOT)
    out: dict[str, str | None] = {}
    for name, found in slots.items():
        given = [states.get(s) for s in sorted(found)]
        bad = next((s for s in given if s is not None and s != VALIDA), VALIDA)
        out[name] = None if None in given else bad
    return out


def leida(revision: int, said: Mapping[str, Any]) -> Clasificacion:
    def branch(data: Mapping[str, str]) -> Rama:
        return Rama(data["id"], Decimal(data["res"]))

    given = said["range"]
    worst = said["retained_worst"]
    return Clasificacion(
        revision,
        Criterios(*(Criterio(said[name]) for name in ("f1", "f2v", "f2m", "f3"))),
        Estado(said["state"]),
        None if given is None else (Decimal(given[0]), Decimal(given[1])),
        branch(said["branch"]),
        Estado(said["retained_state"]),
        None if worst is None else Decimal(worst),
        branch(said["retained_branch"]),
    )


def escrita(c: Clasificacion, sha256: str) -> dict[str, Any]:
    """The request of a classification, for the evidence of that hash."""

    def branch(rama: Rama) -> dict[str, str]:
        return {"id": rama.rama_id, "res": str(rama.res)}

    return {
        "evidence_sha256": sha256,
        "f1": str(c.criterios.f1),
        "f2v": str(c.criterios.f2v),
        "f2m": str(c.criterios.f2m),
        "f3": str(c.criterios.f3),
        "state": str(c.estado),
        "range": None if c.rango is None else [str(end) for end in c.rango],
        "branch": branch(c.rama),
        "retained_state": str(c.estado_retenido),
        "retained_worst": None if c.peor_retenido is None else str(c.peor_retenido),
        "retained_branch": branch(c.rama_retenida),
        "classifier_version": VERSION,
    }


def juzgar(
    conn: psycopg.Connection, vida: Vida, alimento: Alimento, series: Series, paso: Paso
) -> Evaluacion | None:
    """The criteria of the result, or None while it is provisional."""
    try:
        return evaluar(paso, vida.caso, series, intervalos(conn, vida, alimento, paso))
    except SinClasificar:
        return None


def rama(paso: Paso) -> Rama:
    """The branch booked: all its groups, with its corrections."""
    groups = [grupo(a) for a in paso.linea.asentados if a.efecto]
    fixes = [c.key for c in paso.vivo.correcciones]
    return Rama(huella(canonico({"grupos": groups, "correcciones": fixes})), paso.retenido)


def _hecho(asentados: Iterable[Asentado], held: Posicion | None, res: Decimal | None) -> object:
    """What tells one path from another: its events with their effect, its money, and what it
    leaves open, with its cost or its margin. The same events may take other amounts, as with a
    mark that came late."""
    did = tuple((p.suceso.id, p.efecto) for a in asentados for p in a.partes)
    left: object = None
    if held is not None:
        book, name = held.book, held.id
        # all its accounts, so that none is forgotten: the margin of Futures, the cost of Spot
        money = frozenset((a, x) for a, x in book.balances.items() if a.position == name and x)
        left = held.abierto, book.futures.get(name), money
    return did, res, left


@dataclass(frozen=True)
class Camino:
    """A path of a step after the entry: what it did, what it holds after it, and its result once
    it has one. The one of a branch without a result has only its name (``clave``)."""

    clave: object
    asentados: tuple[Asentado, ...] = ()
    posicion: Posicion | None = None
    res: Decimal | None = None


def caminos(paso: Paso) -> tuple[Camino, ...]:
    """All that the step simulated: what is booked, with its corrections, the line of each world,
    and the branches that they do not follow. Two are one only if they did the same with the same
    money."""
    found: dict[object, Camino] = {}

    def note(asentados: Iterable[Asentado], held: Posicion | None, res: Decimal | None) -> None:
        done = tuple(asentados)
        key = _hecho(done, held, res)
        end = res if held is not None and held.cerrada else None
        found[key] = Camino(key, done, held, end)

    for line in (paso.linea, *(m.linea for m in paso.mundos.todos)):
        end = paso.retenido if line is paso.linea else line.posicion.res
        note(line.asentados[1:], line.posicion, end)
        for life in line.otras:
            held = next((a.posicion for a in reversed(life.asentados) if a.posicion), None)
            note(life.asentados, held, held and held.res)
        for res in line.resoluciones:  # a branch that lacked something, or was not even looked at
            lost = [None] if res.ramas is None else [r for r in res.ramas if r.posicion is None]
            there = _hasta(line, res) if lost else None
            for key in ((there, res.clave, r and r.orden) for r in lost):
                found[key] = Camino(key)
    return tuple(found.values())


def finales(paso: Paso) -> tuple[Decimal | None, int]:
    """The worst end known of all that the step simulated, and how many of its continuations have
    none yet (§7.6.6)."""
    ends = [c.res for c in caminos(paso)]
    known = [end for end in ends if end is not None]
    return min(known, default=None), sum(end is None for end in ends)


def _hasta(line: Simulacion, res: Resolucion) -> object:
    """What a line had done when it came to a component: what its branches go on from."""
    events = {name for r in res.ramas or () for name in r.orden}
    before = [*line.asentados[:1]]
    for a in line.asentados[1:]:
        if any(p.suceso.id in events for p in a.partes):
            break
        before.append(a)
    held = next((a.posicion for a in reversed(before) if a.posicion), None)
    return _hecho(before[1:], held, held and held.res)


def resumen(juicio: Evaluacion, paso: Paso) -> dict[str, Any]:
    """What the evidence says of the end: the criteria, the range and the windows looked at."""
    return {
        "criterios": [str(c) for c in juicio.criterios.all()],
        "rango": None if juicio.rango is None else [juicio.rango[0], paso.retenido],
        "rama": rama(paso).rama_id,
        "ventanas": len(juicio.ventanas),
        "supuestos": [supuesto(d) for d in juicio.dependencias],
    }


def supuesto(d: Dependencia) -> dict[str, Any]:
    """A supposition that the result rests on, with the values it was made with (§7.6.6)."""
    said: dict[str, Any] = {
        "supuesto": d.supuesto,
        "minuto": d.minuto.isoformat(),
        "registrada": d.registrada.isoformat(),
    }
    if d.vela is not None and d.intervalo is not None:
        said |= {"vela": list(d.vela), "intervalo": list(d.intervalo)}
    if d.valor is not None:  # what a T_k was settled with
        said["valor"] = d.valor
    if d.velas:  # its mark, from the two candles that touch it
        said["velas"] = [[v.bajo, v.alto, v.registrada.isoformat()] for v in d.velas]
    return said


def _anterior(conn: psycopg.Connection, vida: Vida) -> Clasificacion | None:
    row = conn.execute(ANTERIOR, (vida.caso.resultado,)).fetchone()
    if row is None:
        return None
    return leida(row[0], json.loads(row[1]) if isinstance(row[1], str) else row[1])


def clasificacion(
    conn: psycopg.Connection, vida: Vida, juicio: Evaluacion, paso: Paso, revision: int, sha: str
) -> dict[str, Any]:
    """The request of ``trading.classify_result`` for the evidence just written."""
    kept = paso.retenido
    if juicio.rango is not None and kept > juicio.rango[1]:
        raise SinClasificar(f"{vida.reserva}: what is booked is better than its worst end")
    ends = None if juicio.rango is None else (juicio.rango[0], kept)
    before = _anterior(conn, vida)
    return escrita(clasificar(revision, juicio.criterios, ends, rama(paso), before), sha)


def renuncia(conn: psycopg.Connection, vida: Vida, paso: Paso) -> dict[str, Any]:
    """The classification of a result whose bound the owner gives up (§7.6.6), for its last
    revision: what nobody proved counts as failed, so it is ``no_verificable``."""
    failed = Criterio.FALLA
    criteria = Criterios(failed, failed, Criterio.NO_APLICA, failed)
    found = clasificar(vida.revision, criteria, None, rama(paso), _anterior(conn, vida))
    return escrita(found, huella(canonico(vida.evidencia)))


__all__ = [
    "Camino",
    "caminos",
    "clasificacion",
    "escrita",
    "finales",
    "intervalos",
    "juzgar",
    "leida",
    "rama",
    "ranuras",
    "renuncia",
    "resumen",
]
