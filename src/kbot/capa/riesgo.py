"""The cycle of the risk (``02`` §7.5.2, §7.5.4, §7.5.6 and §7.5.9): evaluate the account, and
decide one intent.

Each one is a transaction of class ``riesgo``: the account taken, its snapshot, the F4 over it, and
the record of what the F4 said. The base checks everything it can check without deciding again.

* **The F4 receives what is stored.** The snapshot, the state and the intent go to the F4 read back
  from their canonical bytes, so ``auditar`` decides again over the same input.
* **The set of parameters** is the one the base says is in force. A proposal of the configuration is
  looked at only in the evaluations, with its own snapshot, and comes into force in the evaluation
  that finds every life covered. With no set there is no evaluation; when the one in force cannot
  be recovered, the halt ``parametros`` is raised too.
* **Each evaluation says who decided it and how far the audit got**: the identity of the F4, and
  what ``auditar`` found since the evaluation before. A difference breaks ``invariants_ok``. A
  snapshot without form cannot carry it to the F4, so the next evaluation audits the same again.
* **A snapshot without form** is evaluated and recorded (``foto_invalida``), but brings no set into
  force: an account that is still new stays so. An exit or a stop move waits for a snapshot with
  form, because its rejection would be final; an entry is rejected.

* **While an action of the watchdog waits**, nothing else is evaluated nor decided: first, its own
  evaluation (``actuaciones``, §7.7.7).

Nothing is kept inside a transaction: ``Memoria`` comes back with the result, and the process
keeps it only once the transaction is committed."""

from __future__ import annotations

import functools
import hashlib
import json
import platform
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
import pydantic
from psycopg.types.json import Jsonb
from pydantic import ValidationError

import kbot
from kbot.capa import foto as fotos
from kbot.capa.captura import Par
from kbot.capa.cuenta import en_cuenta
from kbot.capa.foto import Foto, Proceso
from kbot.capa.libro import Seguidor
from kbot.capa.parametros import Conjunto, Irrecuperable, vigente
from kbot.core.decimal import accounting, quantize_scale
from kbot.core.jcs import canonicalize
from kbot.ledger.events import Reserva
from kbot.limits import RiskLimits
from kbot.risk.gate import Decision, GateResult, Intent, decidir
from kbot.risk.params import RiskParameters
from kbot.risk.quantize import Trace, to_record
from kbot.risk.sizing import Sizing
from kbot.risk.snapshot import Snapshot, SnapshotError
from kbot.risk.states import (
    Evaluation,
    InvalidSnapshot,
    OwnerAction,
    RiskState,
    evaluar,
    state_problem,
)

ESPACIO: Final = uuid.uuid5(uuid.NAMESPACE_URL, "kbot:capa")
SCALE: Final = 18
AVISO: Final = "capa:motivos:"  # the identity of an alert of the layer, before its evaluation

ESTADO: Final = """
SELECT s.seq, s.state, s.state_sha256 FROM trading.risk_states s
WHERE s.paper_account_id = %s ORDER BY s.seq DESC LIMIT 1
"""

# Those that use the valuation wait while the account is half settled (§7.7.1), as in the base.
ACCIONES: Final = """
SELECT a.audit_id, a.kind, a.restored FROM trading.owner_actions a
WHERE a.paper_account_id = %s
  AND NOT EXISTS (SELECT 1 FROM trading.owner_action_results r WHERE r.audit_id = a.audit_id)
  AND (a.kind NOT IN ('reiniciar_pico', 'reanudar_tras_dd')
    OR NOT trading.is_half_settled(a.paper_account_id))
ORDER BY a.audit_id COLLATE "C"
"""

CONJUNTO: Final = """
SELECT s.seq FROM trading.parameter_sets s
WHERE s.paper_account_id = %s ORDER BY s.seq DESC LIMIT 1
"""

# What the layer noted in the last evaluation without an intent.
MOTIVOS: Final = """
SELECT e.record::jsonb -> 'capa' -> 'motivos' FROM trading.risk_evaluations e
WHERE e.paper_account_id = %s AND e.kind = 'evaluar' ORDER BY e.seq DESC LIMIT 1
"""

# The oldest action of the watchdog that waits for its evaluation (§7.7.7): while there is one, the
# base admits no other.
APLICADA: Final = """
SELECT a.action_id, a.request, a.snapshot FROM ops.watchdog_actions a
WHERE a.paper_account_id = %s AND (
    SELECT s.state FROM ops.watchdog_action_states s
    WHERE s.action_id = a.action_id ORDER BY s.step DESC LIMIT 1
) = 'aplicada'
ORDER BY a.seq LIMIT 1
"""

A_MEDIAS: Final = "SELECT trading.is_half_settled(%s)"
NUEVA: Final = "SELECT trading.account_is_new(%s)"
PARADA: Final = "SELECT ops.set_halt(%s, 'parametros', %s, %s)"
EVALUAR: Final = "SELECT trading.record_evaluation(%s, %s)"
AUTORIZAR: Final = "SELECT trading.authorize(%s, %s)"
BUSCAR: Final = "SELECT trading.find_intent(%s, %s, %s, %s)"
RECHAZAR: Final = "SELECT trading.refuse_intent(%s, %s, %s)"


@dataclass(frozen=True)
class Diferencia:
    """An evaluation that the F4 does not decide again as it is stored, and in what."""

    evaluation_id: str
    que: tuple[str, ...]


@dataclass(frozen=True)
class Auditoria:
    """What ``auditar`` found since the audit that the last evaluation records."""

    desde: int  # the ``seq`` where that one got
    hasta: int  # the ``seq`` of the last evaluation it covers
    completa: bool  # that one was the last of the account
    revisadas: int = 0
    sin_comparar: int = 0  # decided with other code or other limits
    diferencias: tuple[Diferencia, ...] = ()

    def entregada(self, foto: Snapshot | InvalidSnapshot) -> Auditoria:
        """What an evaluation over ``foto`` records. The F4 sees the differences in the health of
        the snapshot: without it, nothing is covered."""
        if isinstance(foto, Snapshot):
            return self
        return Auditoria(self.desde, self.desde, False)


@dataclass(frozen=True)
class Servicio:
    """What the process brings to an account; everything else comes from the base."""

    cuenta: int
    run_id: str
    limites: RiskLimits  # the ones of the installed code
    aprobados: Path
    propuesta: Conjunto | None  # the set that the configuration names
    propuesta_invalida: str | None  # or why there is none
    auditoria: Auditoria
    arranque: bool
    latido_watchdog: datetime | None

    def proceso(self, evaluation_id: str, ledger: bool) -> Proceso:
        return Proceso(
            run_id=self.run_id,
            evaluation_id=evaluation_id,
            ledger=ledger,
            auditoria=not self.auditoria.diferencias,
            arranque=self.arranque,
            latido_watchdog=self.latido_watchdog,
        )


@dataclass(frozen=True)
class Memoria:
    """What the process keeps of an account between transactions. All of it comes from the base,
    and a process starts with nothing."""

    seguidor: Seguidor
    vigente: tuple[int, Conjunto] | None = None

    @classmethod
    def nueva(cls, cuenta: int) -> Memoria:
        return cls(Seguidor(cuenta))


@dataclass(frozen=True)
class SinEvaluar:
    """Nothing was evaluated, and why."""

    motivo: Literal["actuacion_pendiente", "conjunto_irrecuperable", "sin_conjunto"]
    detalle: str


@dataclass(frozen=True)
class Evaluada:
    evaluation_id: str
    foto: Snapshot | InvalidSnapshot
    evaluacion: Evaluation
    adoptado: str | None  # the version of the set that came into force with it
    sin_cubrir: tuple[str, ...]  # the lives that the proposal does not cover


@dataclass(frozen=True)
class Decidida:
    """An intent after a pass over it: as the base sees it, and what the F4 said in this pass."""

    intencion: Mapping[str, Any] | None  # None: it is not registered
    resultado: GateResult | None = None
    espera: str | None = None  # why it is not decided yet


# from here, what is decided without the base


def canonico(value: object) -> str:
    return canonicalize(to_record(value)).decode("utf-8")


def huella(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@functools.cache
def identidad_f4() -> str:
    """What decides the bytes of an evaluation: the F4, what it uses of the project and the
    versions of Python and pydantic (whose words a rejection for its form carries)."""
    root = Path(kbot.__file__).parent
    shared = ("core/clock.py", "core/decimal.py", "core/jcs.py", "limits.py")
    files = [*root.glob("risk/*.py"), *(root / name for name in shared)]
    given = {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()) for f in files}
    versions = {"python": platform.python_version(), "pydantic": pydantic.VERSION}
    return huella(canonico(versions | {name: found.hexdigest() for name, found in given.items()}))


@dataclass(frozen=True)
class Partida:
    """The state from which an evaluation starts (§7.5.4)."""

    seq: int | None
    texto: str | None  # its bytes, if their hash is the stored one
    estado: RiskState | Literal["cuenta_nueva", "estado_perdido"]

    @classmethod
    def de(cls, fila: tuple[int, str, str] | None, nueva: bool) -> Partida:
        """``fila``: the last state stored (seq, text and hash). A text that is not the one of its
        hash, or without the form of a state, is a lost state (§6.10.2)."""
        if fila is None:
            return cls(None, None, "cuenta_nueva" if nueva else "estado_perdido")
        seq, text, sha256 = fila
        if huella(text) != sha256:
            return cls(seq, None, "estado_perdido")
        try:
            return cls(seq, text, RiskState.model_validate_json(text))
        except ValidationError:
            return cls(seq, None, "estado_perdido")

    def origen(self, at: datetime, params: RiskParameters) -> str:
        """Where the state that the F4 leaves comes from: a saved state that the F4 does not trust
        at ``at`` is a lost one."""
        if not isinstance(self.estado, RiskState):
            return self.estado
        return "estado_perdido" if state_problem(self.estado, at, params) else "guardado"

    def deja(self, estado: RiskState) -> str:
        """The bytes of the state after the evaluation: the stored ones, if it is the same."""
        same = self.texto is not None and estado == self.estado
        return self.texto if same else canonico(estado)  # type: ignore[return-value]


def accion(audit_id: str, kind: str, restored: str | None) -> OwnerAction:
    """An action of the owner as it was stored. A state to restore without its form goes without
    it, and the F4 refuses the action."""
    state = None
    if restored is not None:
        try:
            state = RiskState.model_validate_json(restored)
        except ValidationError:
            state = None
    return OwnerAction(kind=kind, audit_id=audit_id, restored=state)  # type: ignore[arg-type]


def intencion(solicitud: str) -> Intent | Mapping[str, object]:
    """The intent of a registered request. A request that is not the canonical record of an intent
    goes as it is, and the F4 rejects it for its form."""
    try:
        intent = Intent.model_validate_json(solicitud)
    except ValidationError:
        intent = None
    if intent is not None and canonico(intent) == solicitud:
        return intent
    raw: Mapping[str, object] = json.loads(solicitud)
    return raw


def rechazo(vista: Mapping[str, Any], at: datetime) -> str | None:
    """The refusal of the layer that belongs to an intent at ``at`` (the table of §7.5.6)."""
    if vista["state"] == "imposible":
        return "cobertura_imposible"
    if vista["state"] in ("registrada", "cubierta"):
        late = at > datetime.fromisoformat(vista["deadline"])
        if late:
            return "sin_cobertura" if vista["state"] == "registrada" else "admision_vencida"
    return None


def efectivo(sizing: Sizing) -> Decimal:
    """The cash of the reservation of an entry: X · P_e · (1 + f_e + s_e), rounded up (§6.9.8)."""
    slippage = sizing.entry_slippage.value if sizing.entry_slippage is not None else None
    parts = (sizing.exposure, sizing.entry_price, sizing.fee, slippage)
    if any(part is None for part in parts):
        raise ValueError("an authorized entry without its size")
    exposure, price, fee, slip = parts
    with accounting():
        exact = exposure * price * (1 + fee + slip)  # type: ignore[operator]
    return quantize_scale(exact, SCALE, ROUND_CEILING, reason="reserva_de_entrada")


def motivos(
    conjunto: Conjunto,
    lectura: Foto | None,
    propuesta: Mapping[str, Any] | None,
    auditoria: Auditoria,
) -> dict[str, Any]:
    """Why the snapshot has something missing or not proved, and why the proposal is not the set
    in force: what the F4 does not see, or sees without its cause."""

    def by_pair(found: Mapping[Par, str]) -> dict[str, str]:
        return {f"{market}:{symbol}": why for (market, symbol), why in sorted(found.items())}

    return {
        "auditoria": [f"{d.evaluation_id}: {', '.join(d.que)}" for d in auditoria.diferencias],
        "calibracion": conjunto.motivo,
        "fuera": by_pair(lectura.fuera) if lectura else {},
        "propuesta": dict(propuesta) if propuesta else None,
        "rotos": list(lectura.rotos) if lectura else [],
        "sin_comision": by_pair(lectura.sin_comision) if lectura else {},
        "sin_reconciliar": list(lectura.sin_reconciliar) if lectura else [],
    }


def aviso(ahora: dict[str, Any], antes: dict[str, Any] | None, evaluation_id: str) -> list[Any]:
    """The alert of the layer: one for each change of its reasons, also when they go away."""
    if ahora == antes or (antes is None and not any(ahora.values())):
        return []
    severity = "critica" if ahora["auditoria"] or ahora["calibracion"] else "aviso"
    data = canonico({"gravedad": severity, "motivos": ahora})
    return [{"kind": "alerta", "identity": AVISO + evaluation_id, "data": data}]


def solicitud(
    *,
    servicio: Servicio,
    evaluation_id: str,
    partida: Partida,
    foto: Snapshot | InvalidSnapshot,
    texto_foto: str,
    evaluacion: Evaluation,
    conjunto: Conjunto,
    adoptado: bool,
    motivos: Mapping[str, Any],
    redondeos: Trace,
    avisos: Iterable[Any] = (),
) -> dict[str, Any]:
    """The request of ``trading.record_evaluation``."""
    state = partida.deja(evaluacion.state)
    layer = {
        "auditoria": servicio.auditoria.entregada(foto),
        "f4": identidad_f4(),
        "motivos": motivos,
        "redondeos": redondeos.roundings,
    }
    record = canonico({"capa": layer, "evaluacion": evaluacion})
    return {
        "evaluation_id": evaluation_id,
        "at": evaluacion.at.isoformat(),
        "run_id": servicio.run_id,
        "base_seq": partida.seq,
        "state": {
            "origin": partida.origen(evaluacion.at, conjunto.parametros),
            "text": state,
            "sha256": huella(state),
        },
        "snapshot": texto_foto,
        "snapshot_sha256": huella(texto_foto),
        "record": record,
        "record_sha256": huella(record),
        "parameters_sha256": hashlib.sha256(conjunto.cuerpo).hexdigest(),
        "limits_sha256": servicio.limites.fingerprint(),
        "effects": [
            *(
                {"kind": e.kind, "identity": e.identity, "data": canonico(dict(e.data))}
                for e in evaluacion.effects
            ),
            *avisos,
        ],
        "actions": [
            {"audit_id": a.audit_id, "kind": a.kind, "applied": a.applied, "reason": a.reason}
            for a in evaluacion.actions
        ],
        "parameter_set": conjunto.solicitud() if adoptado else None,
    }


def autorizacion(
    seguidor: Seguidor, vista: Mapping[str, Any], at: datetime, decision: Decision
) -> dict[str, Any]:
    """The ``decision`` of the request of ``trading.authorize``. Its ids come from the intent, so
    the same decision asks for the same reservation, position and result."""
    record = canonico(decision)
    intent_id = vista["intent_id"]
    given: dict[str, Any] = {
        "intent_id": intent_id,
        "record": record,
        "record_sha256": huella(record),
    }
    if decision.result == "rechazada":
        return given

    def ident(what: str) -> uuid.UUID:
        return uuid.uuid5(ESPACIO, f"{what}:{seguidor.cuenta}:{intent_id}")

    if vista["kind"] == "cierre":
        given["reservation_id"] = str(ident("cierre"))
    if vista["kind"] == "entrada":
        if decision.sizing_b2 is None:
            raise ValueError("an authorized entry without its size")
        order, position = str(ident("reserva")), f"pos-{ident('posicion').hex}"
        key = f"reserva:{order}"
        amount = efectivo(decision.sizing_b2)
        result = {
            "result_id": str(ident("resultado")),
            "class": "posicion",
            "position": position,
            "market": str(vista["market"]).lower(),
        }
        given |= {
            "reservation_id": order,
            "position_id": position,
            "event": seguidor.evento(Reserva(at, key, order, position, amount, event_id=key)),
            "result": {"request": result, "request_sha256": huella(canonico(result))},
        }
    return given


# from here, the transactions


@dataclass(frozen=True)
class Toma:
    """A snapshot read with a set, as the F4 receives it."""

    foto: Snapshot | InvalidSnapshot
    texto: str
    lectura: Foto | None
    redondeos: Trace


def tomar(
    conn: psycopg.Connection,
    cuenta: int,
    at: datetime,
    conjunto: Conjunto,
    proceso: Proceso,
    pares: Iterable[Par],
) -> Toma:
    trace = Trace()
    try:
        found = fotos.leer(conn, cuenta, at, conjunto, proceso, pares, trace)
    except SnapshotError as error:
        invalid = InvalidSnapshot(at, str(error), proceso.run_id, proceso.evaluation_id)
        return Toma(invalid, canonico(invalid), None, trace)
    text = canonico(found.snapshot)
    return Toma(Snapshot.model_validate_json(text), text, found, trace)


def uno(conn: psycopg.Connection, sql: str, *args: Any) -> Any:
    row = conn.execute(sql, args).fetchone()
    return None if row is None else row[0]


def en_vigor(
    conn: psycopg.Connection, servicio: Servicio, memoria: Memoria
) -> tuple[int, Conjunto] | None:
    """The set in force, read again only when the base has another one. Loading it takes the halt
    of its absence away; if it cannot be recovered, raises it."""
    seq = uno(conn, CONJUNTO, servicio.cuenta)
    if seq is None:
        return None
    if memoria.vigente is not None and memoria.vigente[0] == seq:
        return memoria.vigente
    try:
        found = vigente(conn, servicio.cuenta, servicio.aprobados)
    except Irrecuperable as error:
        conn.execute(PARADA, (servicio.cuenta, True, str(error)))
        raise
    conn.execute(PARADA, (servicio.cuenta, False, "conjunto_recuperado"))
    return None if found is None else (seq, found)


def ultima_partida(conn: psycopg.Connection, cuenta: int) -> Partida:
    row = conn.execute(ESTADO, (cuenta,)).fetchone()
    return Partida.de(row, row is None and bool(uno(conn, NUEVA, cuenta)))


def _acciones(conn: psycopg.Connection, cuenta: int) -> tuple[OwnerAction, ...]:
    return tuple(accion(*row) for row in conn.execute(ACCIONES, (cuenta,)).fetchall())


def evaluar_cuenta(
    conn: psycopg.Connection, servicio: Servicio, memoria: Memoria
) -> tuple[Evaluada | SinEvaluar, Memoria]:
    """An evaluation of the account without an intent, recorded with its effects."""
    cuenta = servicio.cuenta

    def trabajo(conn: psycopg.Connection, at: datetime) -> tuple[Evaluada | SinEvaluar, Memoria]:
        after = Memoria(memoria.seguidor.al_dia(conn))
        waiting = uno(conn, APLICADA, cuenta)
        if waiting is not None:
            return SinEvaluar("actuacion_pendiente", waiting), memoria
        try:
            after = replace(after, vigente=en_vigor(conn, servicio, memoria))
        except Irrecuperable as error:
            return SinEvaluar("conjunto_irrecuperable", str(error)), after
        current = None if after.vigente is None else after.vigente[1]
        evaluation_id = str(uuid.uuid4())
        proceso = servicio.proceso(evaluation_id, after.seguidor.resultado.consistente)

        # the proposal, over its own snapshot: it comes into force if it covers every life
        given = servicio.propuesta
        taken, uncovered = None, ()
        noted: dict[str, Any] | None = None
        if servicio.propuesta_invalida is not None:
            noted = {"invalida": servicio.propuesta_invalida}
        if given is not None and (current is None or given.cuerpo != current.cuerpo):
            taken = tomar(conn, cuenta, at, given, proceso, ())
            uncovered = (
                given.parametros.uncovered(taken.foto)
                if isinstance(taken.foto, Snapshot)
                else (f"foto_invalida: {taken.foto.reason}",)
            )
            if uncovered:
                noted = {"version": given.parametros.version, "sin_cubrir": list(uncovered)}
                taken = None
        adopted = taken is not None
        conjunto = given if adopted else current
        if conjunto is None:
            why = servicio.propuesta_invalida or "; ".join(uncovered) or "no se propone ninguno"
            return SinEvaluar("sin_conjunto", why), after
        if taken is None:
            taken = tomar(conn, cuenta, at, conjunto, proceso, ())
        partida = ultima_partida(conn, cuenta)
        found = evaluar(
            taken.foto,
            partida.estado,
            _acciones(conn, cuenta),
            conjunto.parametros,
            servicio.limites,
        )
        reasons = motivos(conjunto, taken.lectura, noted, servicio.auditoria)
        request = solicitud(
            servicio=servicio,
            evaluation_id=evaluation_id,
            partida=partida,
            foto=taken.foto,
            texto_foto=taken.texto,
            evaluacion=found,
            conjunto=conjunto,
            adoptado=adopted,
            motivos=reasons,
            redondeos=taken.redondeos,
            avisos=aviso(reasons, uno(conn, MOTIVOS, cuenta), evaluation_id),
        )
        conn.execute(EVALUAR, (cuenta, Jsonb(request)))
        version = conjunto.parametros.version if adopted else None
        return Evaluada(evaluation_id, taken.foto, found, version, uncovered), after

    return en_cuenta(conn, cuenta, "riesgo", trabajo)


def decidir_intencion(
    conn: psycopg.Connection,
    servicio: Servicio,
    memoria: Memoria,
    tipo: str,
    intent_id: str,
    sha256: str,
) -> tuple[Decidida, Memoria]:
    """One pass over a registered intent, by the table of §7.5.6: the refusal of the layer, the
    decision of the F4, or what it is still waiting for."""
    cuenta = servicio.cuenta

    def trabajo(conn: psycopg.Connection, at: datetime) -> tuple[Decidida, Memoria]:
        after = replace(memoria, seguidor=memoria.seguidor.al_dia(conn))
        view = uno(conn, BUSCAR, cuenta, tipo, intent_id, sha256)
        if view is None:
            return Decidida(None), after
        reason = rechazo(view, at)
        if reason is not None:
            return Decidida(uno(conn, RECHAZAR, cuenta, intent_id, reason)), after
        if view["state"] == "registrada":
            return Decidida(view, espera="sin_respuesta"), after
        if view["state"] not in ("cubierta", "lista"):
            return Decidida(view), after
        if view["kind"] == "entrada" and uno(conn, A_MEDIAS, cuenta):
            return Decidida(view, espera="cuenta_a_medias"), after
        if uno(conn, APLICADA, cuenta) is not None:
            return Decidida(view, espera="actuacion_pendiente"), after

        try:
            after = replace(after, vigente=en_vigor(conn, servicio, memoria))
        except Irrecuperable:
            return Decidida(view, espera="conjunto_irrecuperable"), replace(after, vigente=None)
        if after.vigente is None:
            return Decidida(view, espera="sin_conjunto"), after
        conjunto = after.vigente[1]
        evaluation_id = str(uuid.uuid4())
        proceso = servicio.proceso(evaluation_id, after.seguidor.resultado.consistente)
        pair: Par = (view["market"], view["symbol"])
        taken = tomar(conn, cuenta, at, conjunto, proceso, (pair,))
        if isinstance(taken.foto, InvalidSnapshot) and view["kind"] != "entrada":
            return Decidida(view, espera="foto_invalida"), after
        partida = ultima_partida(conn, cuenta)
        found = decidir(
            taken.foto,
            partida.estado,
            _acciones(conn, cuenta),
            intencion(view["request"]),
            conjunto.parametros,
            servicio.limites,
        )
        reasons = motivos(conjunto, taken.lectura, None, servicio.auditoria)
        request = solicitud(
            servicio=servicio,
            evaluation_id=evaluation_id,
            partida=partida,
            foto=taken.foto,
            texto_foto=taken.texto,
            evaluacion=found.evaluation,
            conjunto=conjunto,
            adoptado=False,
            motivos=reasons,
            redondeos=taken.redondeos,
            # its other reasons are also of the instrument it asks for: the evaluations tell them
            avisos=aviso(reasons, None, evaluation_id) if reasons["auditoria"] else (),
        )
        request["decision"] = autorizacion(after.seguidor, view, at, found.decision)
        answer = uno(conn, AUTORIZAR, cuenta, Jsonb(request))
        return Decidida(answer["intent"], found), after

    return en_cuenta(conn, cuenta, "riesgo", trabajo)
