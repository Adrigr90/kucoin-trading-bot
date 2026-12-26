"""How long a crossing takes until it is settled, by the two paths of 02 §7.7.10.

Usage, from the repository root, with a role that reads the tables of ``trading`` and ``market``:

    python -m tools.medir_recorrido --dsn postgresql:///kbot --cuenta 1 [--desde 2027-01-10]
        [--hasta 2027-01-11]

It only reads, and writes a JSON. The two paths go apart, and neither has an instant of the other:
- ``operacion``: from the crossing until the transaction of its step is committed, by the hours
  that ``svc-broker`` kept (``trading.step_times``). The end of a path is between two hours, so
  what it proves of its deadline is one of three things: ``cumplimiento``, ``exceso`` or
  ``indeterminado``. A stop has two milestones: ``orden``, the crossing that gives its order, and
  ``asiento``, the lot that settles it.
- ``modelo``: the simulated instants of each stop, with the check of §7.2.4 as it is.

The percentiles are only of what has its two ends measured. When a batch was published and when a
step was committed are known between bounds, and go apart as such. Nothing of a step whose hours go
back, nor of a confirmation that only bounds, is in any of those of ``operacion``: they are counted.
``modelo`` has no hour of the process, and takes the reception that the feed kept."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import psycopg

from kbot.capa.caso import MICRO, Modelo
from kbot.sim.tiempos import Conformidad, Recorrido, conformidad

RESULTADOS: Final = ("cumplimiento", "exceso", "indeterminado")

PASOS: Final = """
SELECT t.reservation_id::text, t.batch_id, b.recorded_at, t.no_visto_at, t.visto_at, t.pide_at,
       t.toma_at, t.calculado_at, t.escrito_at, t.recibidos, c.kind, c.confirmado_at,
       t.position_id, t.transaction
FROM trading.step_times t
JOIN market.feed_batches b ON b.batch_id = t.batch_id
LEFT JOIN trading.step_confirmations c
    ON c.reservation_id = t.reservation_id AND c.batch_id = t.batch_id
WHERE t.paper_account_id = %(cuenta)s AND t.toma_at >= %(desde)s AND t.toma_at < %(hasta)s
"""
CRUCES: Final = """
SELECT x.position_id, x.name, x.milestone, x.crossed_at, x.crossed_until, x.tau_exec_seconds,
       coalesce(s.released_at, l.released_at), x.written_at, x.transaction
FROM trading.crossings x
LEFT JOIN trading.stop_crossings s
    ON x.milestone = 'orden' AND s.paper_account_id = x.paper_account_id
    AND s.position_id = x.position_id AND 'stop:' || s.stop_seq = x.name
LEFT JOIN trading.lots l
    ON x.milestone = 'asiento' AND l.paper_account_id = x.paper_account_id
    AND l.order_id::text || ':' || l.trigger = x.name
WHERE x.paper_account_id = %(cuenta)s AND x.written_at >= %(desde)s AND x.written_at < %(hasta)s
ORDER BY x.written_at, x.position_id, x.name
"""
# Each stop crossed, with its order, its last lot and the times that its life was simulated with.
# The last lot is that of its last attempt: those of a component are known at once (F5E6B-06).
STOPS: Final = """
SELECT s.position_id, 'stop:' || s.stop_seq, s.observation, s.triggered_at, s.released_at,
       o.decided_at, o.latency_us, l.economic_at, l.known_at, (
           SELECT e.evidence FROM trading.sim_results r
           JOIN trading.sim_evidence e ON e.result_id = r.result_id
           WHERE r.paper_account_id = s.paper_account_id AND r.position_id = s.position_id
           ORDER BY e.revision DESC LIMIT 1
       )
FROM trading.crossings x
JOIN trading.stop_crossings s
    ON s.paper_account_id = x.paper_account_id AND s.position_id = x.position_id
    AND 'stop:' || s.stop_seq = x.name
JOIN trading.sim_orders o
    ON o.paper_account_id = s.paper_account_id AND o.class = 'stop'
    AND o.origin = s.position_id || ':' || s.stop_seq
LEFT JOIN LATERAL (
    SELECT l.economic_at, l.known_at FROM trading.lots l
    WHERE l.order_id = o.order_id ORDER BY l.economic_at DESC, l.seq DESC LIMIT 1
) l ON true
WHERE x.paper_account_id = %(cuenta)s AND x.milestone = 'orden'
  AND x.written_at >= %(desde)s AND x.written_at < %(hasta)s
ORDER BY x.written_at, x.position_id, x.name
"""


@dataclass(frozen=True)
class Paso:
    """The hours of a step, all of the clock of the base."""

    clave: tuple[str, int]
    publicado: datetime  # when its batch was written, before its COMMIT
    no_visto: datetime | None
    visto: datetime
    pide: datetime
    toma: datetime
    calculado: datetime
    escrito: datetime
    recibidos: Mapping[str, datetime]
    clase: str | None = None  # of its confirmation: ``medida``, ``acotada`` or none yet
    confirmado: datetime | None = None

    @property
    def en_orden(self) -> bool:
        hours = [self.visto, self.pide, self.toma, self.calculado, self.escrito]
        return hours == sorted(hours)


@dataclass(frozen=True)
class Camino:
    """The real path of a crossing: from when it was, up to its step."""

    posicion: str
    nombre: str
    hito: str
    cruce: datetime
    cruce_hasta: datetime  # after ``cruce`` only with a candle: it was at some instant between
    plazo: timedelta
    liberado: datetime | None
    paso: Paso | None  # None: its step kept no times


def resultado(camino: Camino) -> str:
    """What the path proves of its deadline: the same rule as ``trading.path_result``."""
    step = camino.paso
    if step is None or not step.en_orden:
        return "indeterminado"
    if step.escrito > camino.cruce_hasta + camino.plazo:
        return "exceso"
    ended = step.confirmado
    if ended is not None and step.escrito <= ended <= camino.cruce + camino.plazo:
        return "cumplimiento"
    return "indeterminado"


def tramos_del_paso(paso: Paso) -> dict[str, timedelta]:
    return {
        "entre_pasos": paso.pide - paso.visto,
        "cuenta": paso.toma - paso.pide,
        "calculo": paso.calculado - paso.toma,
        "escritura": paso.escrito - paso.calculado,
    }


def tramos_del_cruce(camino: Camino) -> dict[str, timedelta]:
    """The reception, if the crossing has an instant and not a minute, and the release. Nothing of a
    step whose hours go back (F5E6B-05)."""
    step = camino.paso
    if step is None or not step.en_orden:
        return {}
    received = step.recibidos.get(camino.nombre)
    if received is None:
        return {}
    out = {}
    if camino.cruce == camino.cruce_hasta:
        out["recepcion"] = received - camino.cruce
    if camino.liberado is not None:
        out["liberacion"] = camino.liberado - received
    return out


def publicacion(camino: Camino) -> tuple[timedelta, timedelta] | None:
    """Between what and what the batch of its step was committed, from the release."""
    step, released = camino.paso, camino.liberado
    if step is None or released is None or not step.en_orden:
        return None
    since = step.publicado if step.no_visto is None else max(step.publicado, step.no_visto)
    return None if since > step.visto else (since - released, step.visto - released)


def percentiles(values: Iterable[timedelta]) -> dict[str, float] | None:
    """The nearest rank: each one is a value that was measured."""
    found = sorted(values)
    if not found:
        return None
    ranks = {f"p{q}": found[max(0, -(-q * len(found) // 100) - 1)] for q in (50, 95, 99)}
    said = {name: value.total_seconds() for name, value in (ranks | {"max": found[-1]}).items()}
    return {"n": len(found), **said}


def _por_nombre(rows: Iterable[Mapping[str, timedelta]]) -> dict[str, Any]:
    kinds: dict[str, list[timedelta]] = {}
    for row in rows:
        for name, value in row.items():
            kinds.setdefault(name, []).append(value)
    return {name: percentiles(values) for name, values in kinds.items()}


def operacion(caminos: Sequence[Camino], pasos: Sequence[Paso]) -> dict[str, Any]:
    good = [p for p in pasos if p.en_orden]
    counts = {
        hito: {r: found.get(r, 0) for r in RESULTADOS}
        for hito in ("orden", "asiento")
        for found in [Counter(resultado(c) for c in caminos if c.hito == hito)]
    }
    published = [found for c in caminos if (found := publicacion(c)) is not None]
    ended = [
        p.confirmado - p.escrito
        for p in good
        if p.clase == "medida" and p.confirmado is not None and p.confirmado >= p.escrito
    ]
    return {
        "resultados": counts,
        "sin_tiempos": sum(c.paso is None for c in caminos),
        "pasos": len(pasos),
        "pasos_con_el_reloj_atrasado": len(pasos) - len(good),
        "confirmaciones": {
            "medida": sum(p.clase == "medida" for p in pasos),
            "acotada": sum(p.clase == "acotada" for p in pasos),
            "ninguna": sum(p.clase is None for p in pasos),
        },
        "tramos_s": _por_nombre(tramos_del_cruce(c) for c in caminos)
        | _por_nombre(tramos_del_paso(p) for p in good),
        "cotas_s": {
            "publicacion": {
                "desde": percentiles(a for a, _ in published),
                "hasta": percentiles(b for _, b in published),
            },
            "confirmacion": {"hasta": percentiles(ended)},
        },
    }


@dataclass(frozen=True)
class Salida:
    """The simulated path of a stop. Without its reception there is nothing to check."""

    recorrido: Recorrido | None
    conformidad: Conformidad | None


def modelo(salidas: Sequence[Salida]) -> dict[str, Any]:
    checked = [(s.recorrido, s.conformidad) for s in salidas if s.recorrido and s.conformidad]
    fails = [c for _, c in checked if c.conforme is False]
    return {
        "salidas": len(salidas),
        "sin_recepcion": len(salidas) - len(checked),
        "conformes": sum(c.conforme is True for _, c in checked),
        "no_conformes": len(fails),
        "abiertas": sum(c.conforme is None for _, c in checked),
        "incumple": dict(Counter(str(what) for c in fails for what in c.incumple)),
        "tramo_excedido": dict(Counter(str(c.tramo_excedido) for c in fails if c.tramo_excedido)),
        "tramos_s": _por_nombre(
            {str(name): value for name, value in r.tramos().items() if value is not None}
            for r, _ in checked
        ),
    }


def leer(
    conn: psycopg.Connection, cuenta: int, desde: datetime, hasta: datetime
) -> tuple[list[Camino], list[Paso], list[Salida]]:
    given = {"cuenta": cuenta, "desde": desde, "hasta": hasta}
    steps: dict[tuple[str, datetime, int], Paso] = {}
    for life, batch, *hours, received, kind, ended, position, transaction in conn.execute(
        PASOS, given
    ):
        came = {name: datetime.fromisoformat(at) for name, at in json.loads(received).items()}
        step = Paso((life, batch), *hours, came, kind, ended)
        steps[position, step.toma, transaction] = step
    paths = [
        Camino(
            *(position, name, milestone, since, until, timedelta(seconds=tau), released),
            steps.get((position, written, transaction)),
        )
        for position, name, milestone, since, until, tau, released, written, transaction in (
            conn.execute(CRUCES, given)
        )
    ]
    by_name = {(c.posicion, c.nombre): c for c in paths}
    exits = []
    for (
        position,
        name,
        seen,
        crossed,
        released,
        decided,
        latency,
        acted,
        known,
        said,
    ) in conn.execute(STOPS, given):
        step_of = by_name[position, name].paso
        received = None if step_of is None else step_of.recibidos.get(name)
        if seen == "entrada":
            received = released  # what crosses it is the entry itself: nothing was received
        if received is None:
            exits.append(Salida(None, None))
            continue
        path = Recorrido(crossed, received, released, decided, acted, known)
        times = Modelo.de(json.loads(said)["modelo"]).tiempos(latency * MICRO)
        exits.append(Salida(path, conformidad(path, times)))
    return paths, list(steps.values()), exits


def medir(
    conn: psycopg.Connection, cuenta: int, desde: datetime, hasta: datetime
) -> dict[str, Any]:
    paths, steps, exits = leer(conn, cuenta, desde, hasta)
    return {
        "cuenta": cuenta,
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "operacion": operacion(paths, steps),
        "modelo": modelo(exits),
    }


def _instante(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--cuenta", type=int, required=True)
    parser.add_argument("--desde", type=_instante, default=datetime(2026, 1, 1, tzinfo=UTC))
    parser.add_argument("--hasta", type=_instante, default=datetime(2100, 1, 1, tzinfo=UTC))
    given = parser.parse_args(argv)
    with psycopg.connect(given.dsn) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        found = medir(conn, given.cuenta, given.desde, given.hasta)
    json.dump(found, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
