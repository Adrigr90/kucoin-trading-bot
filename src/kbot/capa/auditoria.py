"""The audit of the decisions (``02`` §7.5.1): the F4 decides again over what each evaluation
stored, and everything it left is compared byte by byte.

It covers the evaluations that keep their snapshot (§7.5.5). Every evaluation records how far the
audit had got, so the next one, of this process or of another, goes on from there. A difference
reaches the F4 in the first evaluation recorded after it over a snapshot with form
(``invariants_ok`` false), and the general stop it raises stays in the state until the owner lifts
it. Until then every evaluation finds it again.

What was decided with other code or with other limits is counted and not compared: this F4 would
not have to give the same bytes.

It takes no lock. The rows it reads are only ever inserted, and the evaluations of an account are
recorded in the order of ``seq``, under the lock of the account."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Final

import psycopg

from kbot.capa.riesgo import (
    AVISO,
    Auditoria,
    Diferencia,
    Partida,
    accion,
    canonico,
    huella,
    identidad_f4,
    intencion,
)
from kbot.core.clock import from_rfc3339
from kbot.limits import RiskLimits
from kbot.risk.gate import decidir
from kbot.risk.params import RiskParameters
from kbot.risk.snapshot import Snapshot
from kbot.risk.states import InvalidSnapshot, evaluar

TOPE: Final = 100  # [R] evaluations in one call

PUNTO: Final = """
SELECT coalesce((
           SELECT (e.record::jsonb #>> '{capa,auditoria,hasta}')::int8
           FROM trading.risk_evaluations e WHERE e.paper_account_id = %(cuenta)s
           ORDER BY e.seq DESC LIMIT 1
       ), 0),
       coalesce((
           SELECT max(e.seq) FROM trading.risk_evaluations e
           WHERE e.paper_account_id = %(cuenta)s
       ), 0)
"""

SIGUIENTE: Final = """
SELECT e.seq, e.evaluation_id::text, e.snapshot, e.snapshot_sha256, e.record, e.record_sha256,
    e.limits_sha256,
    CASE WHEN b.seq IS NOT NULL THEN ARRAY[b.state, b.state_sha256] END, b.seq,
    l.state, l.state_sha256, CASE WHEN l.evaluation_id = e.evaluation_id THEN l.origin END,
    (SELECT p.body FROM trading.parameter_sets p
     WHERE p.paper_account_id = e.paper_account_id AND p.body_sha256 = e.parameters_sha256
     ORDER BY p.seq LIMIT 1),
    (SELECT coalesce(jsonb_agg(
         jsonb_build_array(a.audit_id, a.kind, a.restored, r.applied, r.reason)
         ORDER BY a.audit_id COLLATE "C"
     ), '[]')
     FROM trading.owner_action_results r
     JOIN trading.owner_actions a ON a.audit_id = r.audit_id
     WHERE r.evaluation_id = e.evaluation_id),
    (SELECT coalesce(jsonb_agg(jsonb_build_array(f.kind, f.identity, f.data)), '[]')
     FROM trading.risk_effects f WHERE f.evaluation_id = e.evaluation_id),
    e.repeated_effects,
    CASE WHEN d.intent_id IS NOT NULL
         THEN jsonb_build_array(i.request, d.record, d.record_sha256) END
FROM trading.risk_evaluations e
JOIN trading.risk_states l
    ON l.paper_account_id = e.paper_account_id AND l.seq = e.state_seq
LEFT JOIN trading.risk_states b
    ON b.paper_account_id = e.paper_account_id AND b.seq = e.base_seq
LEFT JOIN trading.risk_decisions d ON d.evaluation_id = e.evaluation_id
LEFT JOIN trading.intents i ON i.intent_id = d.intent_id
WHERE e.paper_account_id = %(cuenta)s AND e.seq > %(desde)s AND e.seq <= %(hasta)s
  AND e.snapshot IS NOT NULL
ORDER BY e.seq LIMIT 1
"""


@dataclass(frozen=True)
class Guardada:
    """An evaluation as the base keeps it. Every text comes with the hash stored next to it."""

    evaluation_id: str
    foto: tuple[str, str]
    registro: tuple[str, str]
    limites: str
    partida: tuple[int, str, str] | None
    deja: tuple[str, str]
    origen: str | None  # of the state it wrote; None if it left the one it started from
    parametros: str | None
    acciones: tuple[tuple[str, str, str | None, bool, str], ...]
    efectos: tuple[tuple[str, str, str], ...]  # the ones it applied
    repetidos: tuple[tuple[str, str], ...]  # the ones that were applied already
    decision: tuple[str, tuple[str, str]] | None  # the request of its intent, and its record

    @classmethod
    def de(cls, row: tuple[Any, ...]) -> Guardada:
        base = None if row[7] is None else (row[8], *row[7])
        decided = None if row[16] is None else (row[16][0], (row[16][1], row[16][2]))
        return cls(
            evaluation_id=row[1],
            foto=(row[2], row[3]),
            registro=(row[4], row[5]),
            limites=row[6],
            partida=base,
            deja=(row[9], row[10]),
            origen=row[11],
            parametros=row[12],
            acciones=tuple(tuple(a) for a in row[13]),
            efectos=tuple(tuple(e) for e in row[14]),
            repetidos=tuple(tuple(e) for e in row[15]),
            decision=decided,
        )


def foto_guardada(text: str) -> Snapshot | InvalidSnapshot:
    """The snapshot of an evaluation, also the one that had no form."""
    found = json.loads(text)
    if "instruments" in found:
        return Snapshot.model_validate_json(text)
    at = from_rfc3339(found.pop("at"))
    return InvalidSnapshot(at=at, **found)


def revisar(guardada: Guardada, limites: RiskLimits) -> tuple[str, ...] | None:
    """What differs when the F4 of this code decides again, or ``None`` if it cannot be compared:
    another code, or other limits, decided it."""
    texts = {"foto": guardada.foto, "registro": guardada.registro, "estado": guardada.deja}
    if guardada.decision is not None:
        texts["decision"] = guardada.decision[1]
    altered = tuple(name for name, (text, sha256) in texts.items() if huella(text) != sha256)
    if altered:
        return tuple(f"{name}: no es el de su huella" for name in altered)
    try:
        layer = json.loads(guardada.registro[0])["capa"]
        if (layer["f4"], guardada.limites) != (identidad_f4(), limites.fingerprint()):
            return None
        return _comparar(guardada, layer, limites)
    except (ArithmeticError, LookupError, TypeError, ValueError) as error:
        # these very bytes were evaluated once without any error
        return (f"no se puede repetir: {type(error).__name__}: {error}",)


def _comparar(guardada: Guardada, layer: Any, limites: RiskLimits) -> tuple[str, ...]:
    if guardada.parametros is None:
        raise LookupError("el conjunto de parámetros no está")
    foto = foto_guardada(guardada.foto[0])
    params = RiskParameters.model_validate_json(guardada.parametros)
    start = Partida.de(guardada.partida, guardada.origen == "cuenta_nueva")
    given = tuple(accion(*row[:3]) for row in guardada.acciones)
    decided = True
    if guardada.decision is None:
        found = evaluar(foto, start.estado, given, params, limites)
    else:
        request, (record, _) = guardada.decision
        result = decidir(foto, start.estado, given, intencion(request), params, limites)
        found, decided = result.evaluation, canonico(result.decision) == record
    left, origin = start.deja(found.state), start.origen(found.at, params)
    wrote = origin != "guardado" or left != start.texto
    effects = {(e.kind, e.identity): canonico(dict(e.data)) for e in found.effects}
    own = ("alerta", AVISO + guardada.evaluation_id)
    applied = {(kind, name): data for kind, name, data in guardada.efectos if (kind, name) != own}
    kept = {pair: data for pair, data in effects.items() if pair not in guardada.repetidos}
    expected = {
        "foto": canonico(foto) == guardada.foto[0],
        "registro": canonico({"capa": layer, "evaluacion": found}) == guardada.registro[0],
        "estado": left == guardada.deja[0],
        "origen": guardada.origen == (origin if wrote else None),
        "acciones": tuple((a.audit_id, a.applied, a.reason) for a in found.actions)
        == tuple((row[0], *row[3:]) for row in guardada.acciones),
        "efectos": applied == kept and set(guardada.repetidos) <= set(effects),
        "decision": decided,
    }
    return tuple(name for name, same in expected.items() if not same)


def auditar(
    conn: psycopg.Connection,
    cuenta: int,
    limites: RiskLimits,
    tope: int = TOPE,
    previa: Auditoria | None = None,
) -> Auditoria:
    """The audit of the evaluations after the last one it covers, at most ``tope`` of them.

    ``previa`` is the audit of an earlier call, and this one goes on from it. Once an evaluation
    has recorded one, what came before is covered, and the next begins without it."""
    start, last = conn.execute(PUNTO, {"cuenta": cuenta}).fetchone() or (0, 0)
    if previa is None or previa.desde != start:
        previa = Auditoria(start, start, False)
    seq, reviewed, skipped = previa.hasta, previa.revisadas, previa.sin_comparar
    found = list(previa.diferencias)
    for _ in range(tope):
        given = {"cuenta": cuenta, "desde": seq, "hasta": last}
        row = conn.execute(SIGUIENTE, given).fetchone()
        if row is None:
            seq = last
            break
        seq, stored = row[0], Guardada.de(row)
        differs = revisar(stored, limites)
        if differs is None:
            skipped += 1
            continue
        reviewed += 1
        if differs:
            found.append(Diferencia(stored.evaluation_id, differs))
    return Auditoria(start, seq, seq == last, reviewed, skipped, tuple(found))
