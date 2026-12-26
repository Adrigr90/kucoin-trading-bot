"""The end of a life (``02`` §7.2.7, §7.2.12 and §7.5.18): its result is classified with the
evidence of all its windows and its books, and then its instrument and its feed are released.

**The branch that is classified is the one booked,** with its corrections: its result is what is
retained. A revision ``conservada`` leaves a better line that is not booked, and the statistics do
not take it.

**The state of a book is that of the 10 s interval where it is used** (§7.2.5): the one of each
``t_x`` of every line and branch that was simulated. A book whose use is not known, because the
engine only gives its name, answers for every interval in which it was in force."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg

from kbot.capa.caso import Vida, grupo
from kbot.capa.repeticion import Alimento
from kbot.capa.riesgo import canonico, huella
from kbot.market.depth import SLOT_SECONDS, slot_start
from kbot.market.store import slot_states
from kbot.sim.clasificador import Clasificacion, Criterio, Criterios, Estado, Rama, clasificar
from kbot.sim.libros import ultimo_libro
from kbot.sim.motor import Simulacion
from kbot.sim.posicion import SalidaMercado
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


def _leida(revision: int, said: Mapping[str, Any]) -> Clasificacion:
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
    if d.valor is not None:  # that of a T_k, with the two candles that touch it
        candles = [[v.bajo, v.alto, v.registrada.isoformat()] for v in d.velas]
        said |= {"velas": candles, "valor": d.valor}
    return said


def clasificacion(
    conn: psycopg.Connection, vida: Vida, juicio: Evaluacion, paso: Paso, revision: int, sha: str
) -> dict[str, Any]:
    """The request of ``trading.classify_result`` for the evidence just written."""
    kept = paso.retenido
    if juicio.rango is not None and kept > juicio.rango[1]:
        raise SinClasificar(f"{vida.reserva}: what is booked is better than its worst end")
    row = conn.execute(ANTERIOR, (vida.caso.resultado,)).fetchone()
    before = None
    if row is not None:
        said = json.loads(row[1]) if isinstance(row[1], str) else row[1]
        before = _leida(row[0], said)
    ends = None if juicio.rango is None else (juicio.rango[0], kept)
    return escrita(clasificar(revision, juicio.criterios, ends, rama(paso), before), sha)


__all__ = ["clasificacion", "escrita", "intervalos", "juzgar", "rama", "ranuras", "resumen"]
