"""The cycle of the risk with faults (02 §7.5.13, F5-E5b). A model on its own, which knows the
rules and not the code, says what each pass has to leave: whatever was done before it, wherever
the process dies and whatever answer is lost. Rules R1, R2, R3 and R13."""

from __future__ import annotations

import os
import random
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import psycopg
import pytest

from kbot.capa import foto as fotos
from kbot.capa.auditoria import SIGUIENTE, Guardada, auditar, revisar
from kbot.capa.libro import Seguidor
from kbot.capa.riesgo import Evaluada, Snapshot
from tests.db.conftest import past_the_cut
from tests.db.test_alimento import Connect, after
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import future_symbol
from tests.db.test_ciclo_db import Mesa, broken, deep_book, rewrite, same
from tests.db.test_resultados import call, check
from tests.db.test_riesgo_db import act, one
from tests.unit.risk.support import LIMITS

pytestmark = pytest.mark.db

FIRST, LAST = map(int, os.environ.get("KBOT_CICLO_CASES", "0-7").split("-"))
REACHED = (
    "corte", "perdida", "interbloqueo", "sigue", "adopta", "sin_conjunto",
    "conjunto_irrecuperable", "diferencia", "entrada aprobada", "entrada rechazada",
    "entrada consumida", "cierre aprobada", "cierre consumida", "cobertura_imposible",
    "consumida y pasada", "decidida a ciegas", "decidida tras un aviso", "evaluada a medias",
    "entrada que espera a la cuenta", "salida a medias", "el pico espera a la cuenta",
)  # fmt: skip
STEPS = 48
SHORT = 1  # the seconds that a reservation lives under the set «corta»
RECORDS = (
    "trading.record_evaluation",
    "trading.authorize",
    "trading.refuse_intent",
    "ops.set_halt",
)


class Corte(Exception):
    """The process dies before its commit."""


class Averiada:
    """The connection of svc-risk. Once armed, the first statement that records is done, and then
    the process dies or the base breaks a deadlock."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self._conn = conn
        self.armed: Exception | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        done = self._conn.execute(query, *args, **kwargs)
        if self.armed is not None and any(name in str(query) for name in RECORDS):
            armed, self.armed = self.armed, None
            raise armed
        return done


@dataclass
class Intencion:
    datos: dict[str, Any]
    estado: str  # the one of trading.intent_state
    tarde: bool = False  # its deadline has gone by
    resultado: str | None = None  # of the F4
    motivo: str | None = None  # of the refusal of the layer
    consumo: str | None = None  # None until it is consumed
    asentada: bool = False
    cantidad: int = 0
    caduca: datetime | None = None
    efectivo: D = D(0)
    fin: set[str] = field(default_factory=set)  # how its reservation may have ended
    vista: dict[str, Any] = field(default_factory=dict)  # as its consumption left it

    @property
    def clase(self) -> str:
        return str(self.datos["kind"])

    @property
    def viva(self) -> bool:
        """An entry whose reservation holds its cash."""
        return self.clase == "entrada" and bool(self.cantidad) and not self.fin

    @property
    def pendiente(self) -> int:
        """What a close still has to sell."""
        return 0 if self.clase != "cierre" or self.fin else self.cantidad


@dataclass
class Vida:
    posicion: str
    contratos: int
    stop: D


@dataclass
class Modelo:
    evaluaciones: int = 0
    vigente: str | None = None  # the set in force
    conocido: bool = False  # the process has it, and needs no approval any more
    aprobado: bool = True
    propuesta: str | None = None
    irrecuperable: bool = False  # the halt «parametros» is raised
    parada: bool = False
    a_medias: bool = False  # something was booked after the last whole round of the broker
    anotado: bool = False  # the last evaluation without an intent has a reason of the layer
    sin_auditar: list[bool] = field(default_factory=list)  # whether each one was rewritten
    reescritas: int = 0
    acciones: dict[str, str] = field(default_factory=dict)
    intenciones: list[Intencion] = field(default_factory=list)
    vida: Vida | None = None
    caja: D = D(10_000)


@dataclass
class Dicho:
    """What the model says of an evaluation that is recorded."""

    bloqueos: set[str]
    acciones: list[tuple[str, bool, str]]
    difiere: bool


class Averias:
    """An account, its model and the steps so far, which go with every failure."""

    def __init__(self, mesa: Mesa, case: int, patch: pytest.MonkeyPatch) -> None:
        self.mesa, self.patch, self.rng = mesa, patch, random.Random(case)
        self.service = Averiada(mesa.service)
        mesa.service = self.service  # type: ignore[assignment]
        self.m, self.steps, self.seen = Modelo(), [f"case {case}"], Counter[str]()
        self.m.propuesta = self.rng.choice(("larga", "corta"))
        self.leer = fotos.leer
        self.sets = {"larga": mesa.set, "corta": mesa.propose(
            "corta", reservation_ttl_seconds=SHORT
        ), "ajena": mesa.propose("ajena", b_d={}, g_1m={future_symbol(): D("0.002")})}  # fmt: skip
        self.names = {found.parametros.version: name for name, found in self.sets.items()}

    # the failures

    def same(self, rule: str, what: str, found: Any, expected: Any) -> None:
        same(rule, f"{what} after {'; '.join(self.steps)}", found, expected)

    def paradas(self) -> None:
        self.same("R13", "the halts", self.mesa.halts(),
                  ["parametros"] if self.m.irrecuperable else [])  # fmt: skip

    def regla(self, other: str) -> str:
        """The rule of what the base refuses to a pass: the one of the set in force, if the
        memory of the process has an earlier one."""
        return other if self.m.conocido or self.mesa.memoria.vigente is None else "R13"

    # a pass of the process

    def pasa(self, work: Callable[[], Any], ciega: bool) -> Any:
        """The answer of a pass, or None if the process died in it."""
        fault = self.rng.choice(("bien", "bien", "bien", "corte", "perdida", "interbloqueo"))
        kept = self.mesa.memoria
        self.service.armed = {
            "corte": Corte(),
            "interbloqueo": psycopg.errors.DeadlockDetected(),
        }.get(fault)
        self.patch.setattr(fotos, "leer", broken if ciega else self.leer)
        try:
            found = work()
        except Corte:
            self.steps[-1] += " (corte)"
            self.seen["corte"] += 1
            self.same("R2", "the memory of a process that dies", self.mesa.memoria, kept)
            return None
        finally:
            reached, self.service.armed = self.service.armed is None, None
            self.patch.setattr(fotos, "leer", self.leer)
        if fault == "perdida":
            self.mesa.memoria = kept
        if fault != "bien" and (reached or fault == "perdida"):
            self.steps[-1] += f" ({fault})"
            self.seen[fault] += 1
        self.lost = fault == "perdida"
        return found

    def carga(self) -> bool:
        """The process needs the set in force: whether it has it, now or already."""
        if self.m.vigente is None or self.m.conocido:
            return True
        self.m.irrecuperable = not self.m.aprobado
        return self.m.aprobado

    def cubre(self, name: str) -> bool:
        return name != "ajena" or (
            self.m.vida is None and not any(i.viva for i in self.m.intenciones)
        )

    def registra(self, at: datetime, ciega: bool, tope: int | None) -> Dicho:
        """What an evaluation recorded at ``at`` does to the account, without its decision."""
        m = self.m
        m.evaluaciones += 1
        audited = len(m.sin_auditar) if tope is None else min(tope, len(m.sin_auditar))
        differs = any(m.sin_auditar[:audited])
        if not ciega:
            del m.sin_auditar[:audited]
        done, waiting = [], {}
        for audit_id, kind in sorted(m.acciones.items()):
            if m.a_medias and kind == "reiniciar_pico":
                waiting[audit_id] = kind  # it uses the valuation: until a whole round
                self.seen["el pico espera a la cuenta"] += 1
            elif ciega:
                done.append((audit_id, False, "foto_invalida"))
            elif kind == "reiniciar_pico":
                done.append((audit_id, True, "aplicada"))
            elif not m.parada:
                done.append((audit_id, False, "sin_parada"))
            elif differs:
                done.append((audit_id, False, "causa_no_resuelta"))
            else:
                m.parada = False
                done.append((audit_id, True, "aplicada"))
        m.acciones = waiting
        began = differs and not ciega and not m.parada
        m.parada |= began
        for i in m.intenciones:
            if i.viva and i.consumo is None:
                assert i.caduca is not None
                if began:
                    i.fin.add("cancelada")
                if i.caduca <= at and not ciega:
                    i.fin.add("caducada")
                if i.fin:
                    m.caja += i.efectivo
                    self.seen[f"reserva {'+'.join(sorted(i.fin))}"] += 1
        blocks = {"parada_general"} if m.parada else set()
        if m.a_medias and not ciega:
            blocks.add("cuenta_a_medias")
            self.seen["evaluada a medias"] += 1
        return Dicho(blocks | ({"foto_invalida"} if ciega else set()), done, differs)

    # the operations

    def ronda(self) -> None:
        """svc-broker takes every life to the last batch, and supervises them all until it."""
        self.steps.append("round")
        self.same("PR4", "whether the round is whole", self.mesa.supervised(), True)
        self.m.a_medias = False

    def evalua(self) -> None:
        m, ciega = self.m, self.rng.random() < 0.2
        if self.rng.random() < (0.2 if m.a_medias else 0.6):
            self.ronda()
        tope = self.rng.choice((None, None, 1, 2))
        self.steps.append(f"evaluate{' blind' * ciega}{'' if tope is None else f' tope {tope}'}")
        changes: dict[str, Any] = {
            "propuesta": self.sets.get(m.propuesta or ""),
            "propuesta_invalida": "rota" if m.propuesta == "rota" else None,
        }
        if tope is not None:
            changes["auditoria"] = auditar(self.mesa.conn, self.mesa.paper, LIMITS, tope=tope)
        rule = self.regla("R1")
        found = self.pasa(lambda: self.mesa.evaluate(rule, ronda=False, **changes), ciega)
        if found is None:
            return
        if not self.carga():
            self.same("R13", "what it says", getattr(found, "motivo", found),
                      "conjunto_irrecuperable")  # fmt: skip
            self.seen["irrecuperable"] += 1
            return
        given = m.propuesta if m.propuesta in self.sets and m.propuesta != m.vigente else None
        adopted = given if given and not ciega and self.cubre(given) else None
        if m.vigente is None and adopted is None:
            why = "sin_conjunto"
            self.same("R13", "what it says", getattr(found, "motivo", found), why)
            self.seen[why] += 1
            return
        check("R1", isinstance(found, Evaluada), f"{found} after {self.steps}")
        self.same("R13", "the set it adopts", self.names.get(found.adoptado), adopted)
        self.same("R13", "whether the proposal waits", bool(found.sin_cubrir),
                  given is not None and adopted is None)  # fmt: skip
        self.seen["adopta" if adopted else "no cubre" if given else "sigue"] += 1
        # its memory has the set it read, and never the one that it has just adopted
        m.conocido = adopted is None and (self.known or not self.lost)
        m.vigente = adopted or m.vigente
        if not ciega:
            self.foto(found.foto)
        said = self.registra(found.evaluacion.at, ciega, tope)
        self.juzga(found.evaluacion, said)
        waits = given is not None and adopted is None
        m.anotado = said.difiere or waits or m.propuesta == "rota"
        self.guardada()

    def juzga(self, evaluation: Any, said: Dicho) -> None:
        self.paradas()  # the set of the evaluation is there, so its halt is not
        self.same("R1", "its blocks", set(evaluation.account_blocks), said.bloqueos)
        self.same("R1", "the actions of the owner",
                  [(a.audit_id, a.applied, a.reason) for a in evaluation.actions],
                  said.acciones)  # fmt: skip
        if said.difiere:
            self.seen["diferencia"] += 1

    def guardada(self) -> None:
        """Whether the base keeps the snapshot of the last one: the next audit goes over it."""
        kept = call(
            self.mesa.conn,
            "SELECT snapshot IS NOT NULL FROM trading.risk_evaluations"
            " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
            self.mesa.paper,
        )
        if kept:
            self.m.sin_auditar.append(False)

    def foto(self, snapshot: Snapshot) -> None:
        """The lives and the cash that the F4 sees, before what its evaluation does."""
        m, vida = self.m, self.m.vida
        held = [(vida.posicion, vida.contratos, vida.stop)] if vida else []
        self.same("R13", "the positions",
                  [(p.position_id, p.contracts, p.stop) for p in snapshot.futures_positions],
                  held)  # fmt: skip
        self.same("R13", "the cash", snapshot.account.cash_free, m.caja)
        found = Counter((r.kind, r.cash_reserved) for r in snapshot.reservations)
        entries = Counter(("entrada", i.efectivo) for i in m.intenciones if i.viva)
        closes = Counter(("cierre", D(0)) for i in m.intenciones if i.pendiente)
        self.same("R13", "the reservations", found, entries + closes)
        # a consumed one no longer ends by its instant: only its lot ends it
        gone = sum(
            r.kind == "entrada" and r.expires_at <= snapshot.at for r in snapshot.reservations
        )
        self.same("R13", "the entries whose instant has gone by", gone, sum(
            i.viva and i.consumo is None and i.caduca is not None and i.caduca <= snapshot.at
            for i in m.intenciones
        ))  # fmt: skip

    def senala(self) -> None:
        late = self.rng.random() < 0.15
        self.steps.append(f"signal{' late' * late}")
        entry = self.mesa.signal(window=0.01) if late else self.mesa.signal()
        if late:
            after(self.mesa.now() + timedelta(milliseconds=20))
        self.m.intenciones.append(Intencion(entry, "registrada", tarde=late))

    def cubierta(self, i: Intencion) -> None:
        refused = self.rng.random() < 0.15
        self.steps.append(f"cover {self.n(i)}{' impossible' * refused}")
        self.mesa.cover(i.datos, kind="imposible" if refused else "abierta")
        i.estado = "imposible" if refused else "cubierta"

    def n(self, i: Intencion) -> str:
        return f"{i.clase} {self.m.intenciones.index(i)}"

    def decide(self, i: Intencion) -> None:
        m, ciega = self.m, self.rng.random() < 0.25
        self.steps.append(f"decide {self.n(i)}{' blind' * ciega}")
        before = i.estado
        rule = self.regla("R15")
        found = self.pasa(lambda: self.mesa.decide(i.datos, rule), ciega)
        if found is None:
            return
        reason = {"imposible": "cobertura_imposible"}.get(before)
        if i.tarde:
            reason = {"registrada": "sin_cobertura", "cubierta": "admision_vencida"}.get(
                before, reason
            )
        if reason is not None:
            i.estado, i.motivo = "rechazada_capa", reason
        waits = "sin_respuesta" if before == "registrada" and not i.tarde else None
        judged = before in ("cubierta", "lista") and reason is None
        if judged:
            if i.clase == "entrada" and m.a_medias:
                waits = "cuenta_a_medias"
                self.seen["entrada que espera a la cuenta"] += 1
            elif not self.carga():
                waits = "conjunto_irrecuperable"
            elif m.vigente is None:
                waits = "sin_conjunto"
            else:
                m.conocido = self.known or not self.lost
                if ciega and i.clase != "entrada":
                    waits = "foto_invalida"
        self.same("R15", "what it waits for", found.espera, waits)
        if not judged or waits is not None:
            self.same("R15", "what the F4 says", found.resultado, None)
            self.seen[waits or reason or "ya decidida"] += 1
            return
        if ciega:
            self.seen["decidida a ciegas"] += 1
        else:
            (text,) = one(self.mesa.conn, "SELECT snapshot FROM trading.risk_evaluations"
                          " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
                          self.mesa.paper)  # fmt: skip
            self.foto(Snapshot.model_validate_json(text))
        said = self.registra(found.resultado.evaluation.at, ciega, None)
        self.juzga(found.resultado.evaluation, said)
        self.seen["decidida tras un aviso"] += m.anotado
        self.seen["salida a medias"] += m.a_medias
        i.estado = "decidida"
        self.resuelve(i, found, said)
        self.guardada()

    def resuelve(self, i: Intencion, found: Any, said: Dicho) -> None:
        """The decision of the F4, by the rules that this account reaches."""
        m, decision, vida = self.m, found.resultado.decision, self.m.vida
        i.resultado = decision.result
        if i.clase == "entrada":
            busy = vida is not None or any(o.viva for o in m.intenciones if o is not i)
            if said.bloqueos:
                expected, why = "rechazada", set(said.bloqueos) <= {*decision.blocks}
            elif busy:
                expected, why = "rechazada", decision.reason == "ocupado"
            elif m.vigente == "ajena":
                expected, why = "rechazada", decision.reason.startswith("parametro_ausente")
            else:
                expected, why = "aprobada", decision.quantity > 0
            self.same("R15", "the entry", decision.result, expected)
            check("R15", why, f"why: {decision.blocks} {decision.reason} after {self.steps}")
            if expected == "aprobada":
                held = found.intencion["reservation"]
                i.cantidad, i.efectivo = int(decision.quantity), D(held["cash_reserved"])
                i.caduca = datetime.fromisoformat(held["expires_at"])
                ttl = SHORT if m.vigente == "corta" else 120
                self.same("R15", "how long it holds", i.caduca - found.resultado.evaluation.at,
                          timedelta(seconds=ttl))  # fmt: skip
                m.caja -= i.efectivo
            self.seen[f"entrada {expected}"] += 1
            return
        here = vida is not None and vida.posicion == i.datos["position_id"]
        if i.clase == "acercar_stop":
            tighter = here and vida is not None and D(i.datos["new_stop"]) > vida.stop
            self.same(
                "R15", "the stop move", decision.result, "aprobada" if tighter else "rechazada"
            )
        else:
            free = vida.contratos - self.cierran() if here and vida is not None else 0
            i.cantidad = min(int(i.datos["quantity"]), free)
            self.same("R15", "the exit", decision.result, "aprobada" if i.cantidad else "rechazada")
            if i.cantidad:
                held = found.intencion["close_reservation"]["quantity"]
                self.same("R15", "what it closes", held, str(i.cantidad))
        self.seen[f"{i.clase} {decision.result}"] += 1

    def cierran(self) -> int:
        """The contracts that the closes of the life still have to sell."""
        return sum(i.pendiente for i in self.m.intenciones)

    def consume(self, i: Intencion) -> None:
        m, vida = self.m, self.m.vida
        self.steps.append(f"consume {self.n(i)}")
        view = self.mesa.consume(i.datos)
        done = view["consumption"]
        i.consumo = done["outcome"]
        here = vida is not None and vida.posicion == i.datos["position_id"]
        if i.clase == "entrada":
            assert i.caduca is not None
            at = datetime.fromisoformat(done["consumed_at"])
            asked = self.mesa.requests[i.datos["intent_id"]]
            cause = "reserva_terminada" if i.fin else None
            if cause is None and at > datetime.fromisoformat(asked["deadline"]):
                cause = "admision_vencida"
            elif cause is None and at >= i.caduca:
                cause = "reserva_caducada"
            if cause is not None and not i.fin:
                i.fin.add("liberada")
                m.caja += i.efectivo
            self.same("R15", "why it is late", done["cause"], cause)
            expected = "consumida" if cause is None else "vencida"
        elif i.clase == "acercar_stop":
            assert not here or vida is not None
            tighter = here and vida is not None and D(i.datos["new_stop"]) > vida.stop
            expected = "consumida" if tighter else "sin_efecto"
            if tighter and vida is not None:
                vida.stop = D(i.datos["new_stop"])
        else:
            expected = "consumida" if i.pendiente and here else "sin_efecto"
        self.same("R15", f"its consumption ({done['cause']})", i.consumo, expected)
        i.vista = view
        self.seen[f"{i.clase} {expected}"] += 1

    def asienta(self, i: Intencion) -> None:
        """The lot of an order: the whole entry at 100, or what the close has, at 101."""
        m = self.m
        self.steps.append(f"settle {self.n(i)}")
        i.asentada = m.a_medias = True
        unit = D("0.1")  # the notional of a contract at 100
        if i.clase == "entrada":
            position, quantity = self.mesa.fills(i.datos, i.vista)
            self.same("R15", "what it buys", quantity, i.cantidad)
            i.fin.add("ejecutada")
            m.caja += i.efectivo - quantity * unit * (1 + D("0.0006"))
            m.vida = Vida(position, quantity, D(95))
            return
        assert m.vida is not None
        order, _ = self.mesa.order(i.datos["intent_id"], "salida")
        self.mesa.synced()
        self.mesa.settle(
            self.mesa.exit(order, m.vida.posicion, i.cantidad, self.mesa.symbol,
                           book=deep_book(self.mesa.feed))
        )  # fmt: skip
        i.fin.add("ejecutada")
        m.vida.contratos -= i.cantidad
        m.caja += i.cantidad * (unit + D("0.001"))
        if m.vida.contratos == 0:
            m.vida = None

    def acerca(self) -> None:
        assert self.m.vida is not None
        level = self.rng.choice(("94", "96", "97", "98"))
        self.pide(self.mesa.tighten(self.m.vida.posicion, level), f"move the stop to {level}")

    def cierra(self) -> None:
        assert self.m.vida is not None
        whole = self.m.vida.contratos
        quantity = self.rng.choice((whole, max(whole // 2, 1), max(whole // 3, 1)))
        cause = f"stop_temporal_{len(self.m.intenciones)}"
        self.pide(self.mesa.close(self.m.vida.posicion, str(quantity), cause), f"close {quantity}")

    def pide(self, intent: dict[str, Any], what: str) -> None:
        if any(i.datos["intent_id"] == intent["intent_id"] for i in self.m.intenciones):
            return
        self.steps.append(what)
        self.m.intenciones.append(Intencion(self.mesa.asks(intent), "lista"))

    def reinicia(self) -> None:
        self.steps.append("restart")
        self.mesa.restart()
        self.m.conocido = False

    def propone(self) -> None:
        self.m.propuesta = self.rng.choice(("larga", "corta", "corta", "ajena", "rota", None))
        self.steps.append(f"propose {self.m.propuesta}")

    def aprueba(self) -> None:
        self.m.aprobado = not self.m.aprobado
        self.steps.append(f"approvals {'back' if self.m.aprobado else 'away'}")
        self.mesa.approve(self.mesa.approvals if self.m.aprobado else [])

    def actua(self) -> None:
        kind = self.rng.choice(("reanudar_parada", "reanudar_parada", "reiniciar_pico"))
        # the order between them, always the same for a case; the rest, never used before
        audit_id = f"a-{self.rng.randrange(1000):03}-{uuid.uuid4().hex}"
        self.steps.append(f"the owner: {kind}")
        act(self.mesa.conn, self.mesa.paper, audit_id=audit_id, kind=kind)
        self.m.acciones[audit_id] = kind

    def reescribe(self) -> None:
        self.steps.append("rewrite the last evaluation")
        evaluation = self.mesa.stored()[0]
        rewrite(self.mesa, "risk_evaluations", "record", evaluation, '{"capa":{', '{"capa": {')
        self.m.sin_auditar[-1] = True
        self.m.reescritas += 1

    def espera(self) -> None:
        """The reservations of the short set go by."""
        self.steps.append("wait")
        after(self.mesa.now() + timedelta(seconds=SHORT))

    def pasada(self, i: Intencion) -> None:
        """An entry consumed in time, and an evaluation once its instant has gone by: it stays."""
        self.consume(i)
        if i.consumo != "consumida":
            return
        assert i.caduca is not None
        self.steps.append("wait for its instant")
        after(i.caduca)
        self.seen["consumida y pasada"] += 1
        self.evalua()

    # what may be done now

    def posibles(self) -> list[tuple[Callable[[], None], int]]:
        """What may be done now, with its weight: what goes on with a life weighs more."""
        m = self.m
        found: list[tuple[Callable[[], None], int]] = [
            (self.evalua, 12 if m.a_medias or not m.vigente else 6),
            # one that starts without the approval of its set in force has to wait for it
            (self.reinicia, 6 if m.vigente and m.conocido and not m.aprobado else 2),
            # with a set in force a proposal that is refused stops nothing: it may stay
            (self.propone, 2 if m.vigente else 1 if m.propuesta in self.sets else 6),
            (self.aprueba, 1 if m.aprobado else 3),
            (self.actua, 4 if (m.parada or m.a_medias) and not m.acciones else 1),
            (self.ronda, 1),
        ]
        asked = ("registrada", "cubierta", "imposible", "lista")
        waiting = [i for i in m.intenciones if i.estado in asked]
        entries = [i for i in waiting if i.clase == "entrada"]
        if len(entries) < 2:
            busy = m.vida is not None or any(i.viva for i in m.intenciones)
            quiet = not busy and not entries
            found.append((self.senala, 10 if quiet or m.a_medias else 2))
        for i in m.intenciones:
            if i in entries and i.estado == "registrada":
                found.append((lambda i=i: self.cubierta(i), 8))
            ready = i.estado in ("cubierta", "lista", "imposible") or i.tarde
            again = i.estado in ("decidida", "rechazada_capa")
            if not again or i is m.intenciones[-1]:
                found.append((lambda i=i: self.decide(i), 1 if again or not ready else 8))
            if i.resultado == "aprobada" and i.consumo is None:
                found.append((lambda i=i: self.consume(i), 5 if i.clase == "entrada" else 9))
                if i.caduca and i.caduca < self.mesa.now() + timedelta(seconds=5) and not i.fin:
                    found += [(self.espera, 5), (lambda i=i: self.pasada(i), 10)]
            if i.consumo == "consumida" and i.clase != "acercar_stop" and not i.asentada:
                found.append((lambda i=i: self.asienta(i), 6))
        if m.vida is not None:
            many = sum(i.clase != "entrada" for i in waiting) > 2
            found += [] if many else [(self.acerca, 3), (self.cierra, 5)]
        if m.sin_auditar and not m.sin_auditar[-1] and self.ultima_guardada():
            found.append((self.reescribe, 1))
        return found

    def ultima_guardada(self) -> bool:
        """The last evaluation keeps its snapshot, so the audit that comes goes over it."""
        return bool(call(
            self.mesa.conn,
            "SELECT snapshot IS NOT NULL FROM trading.risk_evaluations"
            " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
            self.mesa.paper,
        ))  # fmt: skip

    def paso(self) -> None:
        choices = self.posibles()
        (operation,) = self.rng.choices([c for c, _ in choices], [w for _, w in choices])
        self.known = self.m.conocido
        operation()
        self.comprueba()

    # what the base has to keep after each step

    def comprueba(self) -> None:
        m, mesa = self.m, self.mesa
        self.same("R2", "the evaluations", mesa.count(), m.evaluaciones)
        self.paradas()
        self.same("R13", "the set in force", self.names.get(self.vigente()), m.vigente)
        half = call(mesa.conn, "SELECT trading.is_half_settled(%s)", mesa.paper)
        self.same("PR4", "whether the account is half settled", half, m.a_medias)
        for i in m.intenciones:
            intent = i.datos["intent_id"]
            view = call(mesa.conn, "SELECT trading.intent_view(%s)", intent)
            what = self.n(i)
            self.same("R15", f"{what}: its state", view["state"], i.estado)
            self.same(
                "R15", f"{what}: its refusal", (view["refusal"] or {}).get("reason"), i.motivo
            )
            self.same("R15", f"{what}: its decision", (view["decision"] or {}).get("result"),
                      i.resultado)  # fmt: skip
            held = view["reservation"] or view["close_reservation"]
            if held is not None:
                ended = held["outcome"]
                right = ended in i.fin if i.fin else ended is None
                check("R15", right, f"{what} ended {ended}, not {i.fin}, after {self.steps}")
        broken_links = call(
            mesa.conn,
            "SELECT count(*) FROM (SELECT base_seq, lag(state_seq) OVER (ORDER BY seq) AS before"
            " FROM trading.risk_evaluations WHERE paper_account_id = %s) e"
            " WHERE base_seq IS DISTINCT FROM before",
            mesa.paper,
        )
        self.same("R1", "the evaluations that do not start from the state before", broken_links, 0)
        whole = Seguidor(mesa.paper).al_dia(mesa.conn)
        self.same("R1", "the ledger of the process", mesa.memoria.seguidor.al_dia(mesa.conn), whole)

    def vigente(self) -> str | None:
        row = self.mesa.conn.execute(
            "SELECT body::jsonb ->> 'version' FROM trading.parameter_sets"
            " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
            (self.mesa.paper,),
        ).fetchone()
        return None if row is None else row[0]

    def avisadas(self) -> list[str]:
        """The evaluations that gave an alert of the layer: it carries the identity of its own."""
        rows = self.mesa.conn.execute(
            "SELECT dedupe_key FROM ops.events WHERE paper_account_id = %s"
            " AND dedupe_key LIKE 'efecto:%%:alerta:capa:motivos:%%' ORDER BY seq",
            (self.mesa.paper,),
        ).fetchall()
        return [key.rsplit(":", 1)[1] for (key,) in rows]

    def termina(self) -> None:
        """The whole history again: what a new process would see, and what the audit says of it."""
        mesa = self.mesa
        rows = mesa.conn.execute(
            "SELECT evaluation_id::text, kind, record::jsonb -> 'capa' -> 'motivos'"
            " FROM trading.risk_evaluations WHERE paper_account_id = %s ORDER BY seq",
            (mesa.paper,),
        ).fetchall()
        told, before = [], None
        for evaluation, kind, why in rows:
            if kind == "decidir":
                changed = bool(why["auditoria"])
            else:
                changed = why != before and (before is not None or any(why.values()))
                before = why
            told += [evaluation] if changed else []
        self.same("R13", "the evaluations with an alert of the layer", self.avisadas(), told)
        seq, differs = 0, 0
        while True:
            given = {"cuenta": mesa.paper, "desde": seq, "hasta": 2**62}
            row = mesa.conn.execute(SIGUIENTE, given).fetchone()
            if row is None:
                break
            seq = row[0]
            differs += bool(revisar(Guardada.de(row), LIMITS))
        self.same("R14", "what the F4 decides otherwise", differs, self.m.reescritas)


def test_whatever_happens_each_pass_leaves_what_the_model_says(
    admin: psycopg.Connection, connect: Connect, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = Counter[str]()
    for case in range(FIRST, LAST + 1):
        root = tmp_path / str(case)
        root.mkdir()
        past_the_cut()  # the model has no day: no case crosses the cut
        with connect("kbot_risk") as service:
            run = Averias(Mesa(admin, service, root), case, monkeypatch)
            for _ in range(STEPS):
                run.paso()
            run.termina()
            seen += run.seen
    if (FIRST, LAST) == (0, 7):  # the cases of the CI: without these they would say little
        reached = [name for name in REACHED if not seen[name]]
        check("R13", not reached, f"these cases never reach {reached}: {dict(seen)}")
