"""The step of a life in ``svc-broker`` (``02`` §7.2.12 and §7.5.18): what the engine books of it
with the feed recorded so far, written in the base in one transaction.

**A step keeps nothing.** It reads the life and the feed again, and starts from the last evidence.
A process that dies in the middle leaves nothing written; the next one begins from the same place.

**The engine sees the feed up to the mark of the last batch,** and never up to the hour of the
transaction: what was received before it and is not written yet would change what is booked
(§7.3.3).

**The crossing goes first.** The order of a stop is decided when its crossing is written, so the
first step that sees it writes it, and plays the line again with the wait that this gives. The
entry goes alone: its target, which the line needs from then on, is born with it.

**A step says how far it got** (``trading.record_step``, §7.7.5), in its own transaction: up to
which batch, and up to which instant everything of the life is settled. One that runs out of its
limit of work in what is settled leaves nothing written but that. When it is the worlds that do not
fit, what is settled goes on and they wait (``kbot.sim.trabajo.Agotados``).

**The names.** The keys of the events, the orders and the components are those of the engine
(``kbot.capa.caso``). Only the entry is translated: its events name the reservation."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg
from psycopg.types.json import Jsonb

from kbot.capa import caso as casos
from kbot.capa import cierre
from kbot.capa.alimento import Corte, Lectura, corte
from kbot.capa.caso import MICRO, CasoInvalido, Modelo, Vida
from kbot.capa.desmentidos import Llegado, desmentidos, llegados, por_index
from kbot.capa.libro import Seguidor
from kbot.capa.reducida import dudosos
from kbot.capa.repeticion import Alimento, Pedido, leer, series
from kbot.capa.riesgo import ESPACIO, canonico, huella
from kbot.ledger import accounts
from kbot.ledger.book import aplicar
from kbot.ledger.db import payload
from kbot.ledger.events import Event
from kbot.sim.clasificador import Criterio, Criterios, Rama, clasificar
from kbot.sim.libros import LibroRecibido, ultimo_libro
from kbot.sim.lote import Futuros, Spot
from kbot.sim.motor import Asentado, Parte
from kbot.sim.ordenes import Disparo, DisparoEntrada, DisparoVela, VelaLast
from kbot.sim.posicion import Cancelacion, FundingTk, Limitada, MarkLiquidacion, SalidaMercado
from kbot.sim.resultado import Evaluacion
from kbot.sim.trabajo import Agotados, SinTrabajo
from kbot.sim.vivo import Paso, avanzar, iniciar

# The table of tiers that sized the entry, by its instant: it stays with the position. As in the
# photo (``mercado.TIERS``), one without a ceiling has it where no position gets.
TRAMOS: Final = """
SELECT level, min_risk_limit, least(max_risk_limit, 1000000000000), maintain_margin
FROM market.risk_tiers
WHERE market = 'FUTURES' AND symbol = %s AND observed_at = %s
ORDER BY level
"""

# How far the last step of a life got.
ULTIMO: Final = """
SELECT s.batch_id, s.processed_until, s.exhausted
FROM trading.life_steps s
WHERE s.reservation_id = %s
"""

# What the owner asks about a result without a bound: its life, the revision, until when and its
# end, if it has one.
PETICION: Final = """
SELECT v.reservation_id::text, r.revision, r.expires_at, e.outcome
FROM trading.result_resolutions r
JOIN trading.sim_results s ON s.result_id = r.result_id
JOIN trading.risk_reservations v ON v.paper_account_id = s.paper_account_id
  AND v.position_id = s.position_id
LEFT JOIN trading.result_resolution_ends e ON e.audit_id = r.audit_id
WHERE r.paper_account_id = %s AND r.audit_id = %s
"""

AHORA: Final = "SELECT clock_timestamp()"
ENTRADA: Final = "entrada"  # the name of what the engine books first

# What a life starts with (§7.4.6): its target or its close, from the exact mean of its entry.
Arranque = Callable[[psycopg.Connection, Vida, tuple[Decimal, Decimal], datetime], dict[str, Any]]


@dataclass(frozen=True)
class Servicio:
    """What does not change from step to step."""

    cuenta: int
    modelo: Modelo
    arranque: Arranque


@dataclass(frozen=True)
class Hecho:
    """What a step wrote."""

    vida: str
    hasta: datetime | None = None  # None: no batch yet, or nothing new since the last evidence
    paso: Paso | None = None
    grupos: int = 0
    revision: int = 0  # that of its last evidence
    cruce: bool = False
    liberada: bool = False
    asentada: datetime | None = None  # up to where all of it is settled
    agotada: str | None = None  # it ran out of work in what is settled, and wrote nothing
    # when the engine ended, and when the data of each crossing was received (§7.7.10): only of a
    # step that writes a crossing or books something
    calculado: datetime | None = None
    recibidos: dict[str, str] = field(default_factory=dict)
    desmentidos: tuple[Llegado, ...] = ()  # what the life supposed and is not so (§7.6.6)
    par: tuple[str, str] | None = None  # its instrument, to tell them


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _us(span: timedelta) -> int:
    return span // MICRO


def _vela(vela: VelaLast) -> str:
    return f"vela:{vela.minuto.astimezone(UTC):%Y%m%dT%H%M%S%fZ}"


def cruce(vida: Vida, disparo: Disparo | DisparoVela | DisparoEntrada) -> dict[str, Any]:
    """The request of a crossing. It is released when the supervisor knows it: that is the
    instant whose stop in force it crosses."""
    if isinstance(disparo, DisparoEntrada):
        seen = "entrada"
    elif isinstance(disparo, DisparoVela):
        seen = _vela(disparo.vela)
    else:
        seen = f"op:{disparo.operacion.secuencia}"
    return {
        "position_id": vida.caso.posicion.id,
        "stop_seq": disparo.tramo + 1,
        "triggered_at": _iso(disparo.cruce),
        "released_at": _iso(disparo.instante),
        "observation": seen,
        "latency_us": _us(vida.caso.tiempos.lam),
    }


def _pedir(conn: psycopg.Connection, sql: str, *args: Any) -> Any:
    row = conn.execute(sql, args).fetchone()
    if row is None:
        raise RuntimeError(f"{sql} gave nothing")
    return row[0]


def _nuevo_cruce(vida: Vida, paso: Paso) -> Disparo | DisparoVela | None:
    """The trigger of a stop that the step sees and the base does not have yet. The engine gives
    none that comes when the position was already known to be closed."""
    disparo = paso.linea.disparo
    if disparo is None or vida.cruces or isinstance(disparo, DisparoEntrada):
        return None
    return disparo


class _Envio:
    """The requests of a step, each on the book that the one before leaves."""

    def __init__(
        self,
        conn: psycopg.Connection,
        vida: Vida,
        alimento: Alimento,
        seguidor: Seguidor,
        paso: Paso,
    ) -> None:
        self.conn, self.vida, self.alimento, self.paso = conn, vida, alimento, paso
        self.agotados = _agotados(vida, paso)
        self.cuenta = seguidor.cuenta
        self.libro = seguidor.libro
        self.revision = vida.revision
        self.recibidos: dict[str, str] = {}
        self.componentes = [
            "+".join(sorted(name for name, _, _ in f.sucesos))
            for f in vida.fijado
            if len(f.sucesos) > 1
        ]

    def pedir(self, name: str, *args: Any) -> Any:
        marks = ", ".join(["%s"] * (1 + len(args)))
        given = [Jsonb(a) if isinstance(a, dict) else a for a in args]
        return _pedir(self.conn, f"SELECT {name}({marks})", self.cuenta, *given)

    # the evidence

    def evidencia(
        self, asentado: Asentado | None = None, final: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """The next revision of the evidence (§7.2.12, points 9 and 15): what the next step
        starts from, and what the result rests on."""
        state, paso = self.paso.vivo, self.paso
        self.revision += 1
        text = canonico(
            {
                "revision": self.revision,
                "sin_cota": state.bloqueada,
                "bloqueada": state.bloqueada,
                "distinta": state.distinta,
                "falta": paso.mundos.falta,
                "mundos": paso.alcance,
                "agotados": None
                if self.agotados is None
                else {"veces": self.agotados.veces, "hasta": _iso(self.agotados.hasta)},
                "componentes": sorted(self.componentes),
                "corregidos": sorted(state.corregidos),
                "libros": sorted(paso.libros),
                "retenido": paso.retenido,
                "llegados": [x.dicho() for x in llegados(paso, self.alimento)],
                "lote": self.alimento.corte.lote,
                "modelo": self.vida.modelo.registro(),
                "grupo": None if asentado is None else casos.grupo(asentado),
                "final": final,
            }
        )
        return {
            "result_id": self.vida.caso.resultado,
            "revision": self.revision,
            "evidence": text,
            "evidence_sha256": huella(text),
            "available_until": _iso(state.hasta),
        }

    # what is booked

    def asentar(self, a: Asentado) -> None:
        if len(a.partes) > 1:
            self.componentes.append("+".join(sorted(p.suceso.id for p in a.partes)))
            events = [self._parte(p, a.t_con) for p in a.partes]
            times = self.vida.caso.tiempos
            self.pedir(
                "trading.settle_component",
                {
                    "position_id": self.vida.caso.posicion.id,
                    "delta_us": _us(times.delta),
                    "confirmation_us": _us(times.c),
                    "events": events,
                    "evidence": self.evidencia(a),
                },
            )
            return
        (parte,) = a.partes
        name = "book_funding" if isinstance(parte.suceso, FundingTk) else "settle_lot"
        request = self._parte(parte, a.t_con)["request"]
        self.pedir(f"trading.{name}", request | {"evidence": self.evidencia(a)})

    def _parte(self, p: Parte, t_con: datetime) -> dict[str, Any]:
        s = p.suceso
        nothing = {"economic_at": _iso(s.instante), "released_at": _iso(p.t_lib)}
        if isinstance(s, FundingTk):
            if not p.efecto:
                return {"name": s.id, "outcome": "funding_sin_efecto"} | nothing
            return {"name": s.id, "outcome": "funding", "request": self._funding(s, p, t_con)}
        if not p.efecto or isinstance(s, Cancelacion):
            return {"name": s.id, "outcome": "sin_efecto"} | nothing
        return {"name": s.id, "outcome": "lote", "request": self._lote(p, t_con)}

    def _eventos(self, events: Sequence[Event]) -> list[dict[str, Any]]:
        out = []
        for event in events:
            record, self.libro = aplicar(self.libro, replace(event, event_id=event.key))
            out.append(payload(record))
        return out

    def _funding(self, s: FundingTk, p: Parte, t_con: datetime) -> dict[str, Any]:
        records = self._eventos(p.eventos)
        return {
            "position_id": self.vida.caso.posicion.id,
            "funding_time": _iso(s.instante),
            "rate": self._tasa(s),
            "mark": self._supuesto(s) if s.supuesto else self._mark(s.instante),
            "known_at": _iso(t_con),
            "confirmation_us": _us(self.vida.caso.tiempos.c),
            "event": records[0] if records else None,
        }

    def _tasa(self, s: FundingTk) -> dict[str, Any]:
        """The rate that a funding is settled with: the published one, or that of the owner."""
        feed, t_k = self.alimento, s.instante
        known = feed.mercado.declaradas if s.declarada else feed.mercado.funding
        rate = next(r for r in known if r.t_k == t_k)
        audit, recorded = feed.declaradas[t_k] if s.declarada else (None, feed.tasas[t_k])
        said = {
            "value": str(rate.tasa),
            "available_at": _iso(recorded),
            "released_at": _iso(rate.t_lib or t_k),
        }
        return said if audit is None else said | {"declared": audit}

    def _mark(self, t_k: datetime) -> dict[str, Any]:
        mark = next(m for m in self.alimento.mercado.marks if m.tau == t_k)
        return {
            "value": str(mark.valor),
            "available_at": _iso(self.alimento.marks[t_k]),
            "released_at": _iso(mark.t_lib),
        }

    def _supuesto(self, s: FundingTk) -> dict[str, Any]:
        """The mark that never came (02 §7.6.5): known with the last candle of the index around T_k
        and the first mark released after it, that says that the channel went past without it."""
        market = self.alimento.mercado
        recorded = next(x for x in market.sin_mark if x.t_k == s.instante).registrada
        passed = min((m for m in market.marks if m.tau > s.instante), key=lambda m: m.t_lib)
        received = self.alimento.marks[passed.tau]
        return {
            "supposed": "index_5",
            "value": str(s.mark),
            "passed_at": _iso(received),
            "available_at": _iso(max(recorded, received)),
            "released_at": _iso(max(recorded, passed.t_lib)),
        }

    def _lote(self, p: Parte, t_con: datetime) -> dict[str, Any]:
        s, held = p.suceso, self.vida.caso.posicion.id
        more: dict[str, Any] = {}
        if isinstance(s, Limitada):
            order, trigger, kind = s.orden, s.disparador, "limitada"
            self.recibe(f"{order}:{trigger}", self._visto(trigger))
        elif isinstance(s, MarkLiquidacion):
            order, trigger = str(uuid.uuid5(ESPACIO, f"liquidacion:{held}")), s.id
            kind = "liquidacion"
            self.recibe(f"{order}:{trigger}", self.alimento.marks.get(s.instante))
            more["order"] = {"class": kind, "position_id": held, "asset": None}
        elif isinstance(s, SalidaMercado):
            order, trigger, kind = s.orden, self._disparador(s.instante), "propia"
        else:
            raise CasoInvalido(f"{held}: {s.id} books no lot")
        events = self._eventos(p.eventos)
        return self._cuerpo(order, trigger, kind, (s.instante, p.t_lib, t_con), events) | more

    def _visto(self, trigger: str) -> datetime | None:
        """When what crossed a target was received: its operation, or the candle of its minute."""
        market = self.alimento.mercado
        if trigger.startswith("op:"):
            seen = (o.disponible_en for o in market.operaciones if f"op:{o.secuencia}" == trigger)
        else:
            seen = (v.disponible_en for v in market.velas if _vela(v) == trigger)
        return next(seen, None)

    def recibe(self, crossing: str, at: datetime | None) -> None:
        """For the measure only: without its hour the step goes on the same."""
        if at is not None:
            self.recibidos[crossing] = _iso(at)

    def _libro(self, at: datetime) -> LibroRecibido | None:
        """The book that an execution at ``at`` takes: the last one received by then, which is
        the one whose reception the base asks for."""
        return ultimo_libro(self.alimento.mercado.libros, at)

    def _disparador(self, at: datetime) -> str:
        book = self._libro(at)
        if book is None:
            raise CasoInvalido(f"{self.vida.caso.posicion.id}: a lot at {at} without its book")
        return f"libro:{book.libro.book_id}"

    def _cuerpo(
        self,
        order: str,
        trigger: str,
        kind: str,
        times: tuple[datetime, datetime, datetime],
        events: list[dict[str, Any]],
    ) -> dict[str, Any]:
        economic, released, known = times
        said = self.vida.caso.tiempos
        book = self._libro(economic) if kind == "propia" else None
        if book is not None and not book.comprobado:
            book = None  # only an entry that takes nothing gets here with it
        text = canonico({"orden": order, "disparador": trigger, "revision": self.revision + 1})
        return {
            "order_id": order,
            "trigger": trigger,
            "lot": text,
            "lot_sha256": huella(text),
            "chronology": {
                "kind": kind,
                "economic_at": _iso(economic),
                "released_at": _iso(released),
                "known_at": _iso(known),
                "confirmation_us": _us(said.c),
                "book_received_at": None if book is None else _iso(book.disponible_en),
                "book_sequence": None if book is None else int(book.libro.book_id),
                "max_silence_us": None if book is None else _us(said.V),
            },
            "events": events,
            "state": self._estado(),
            "risk_tiers": None,
        }

    def _estado(self) -> dict[str, Any]:
        """What the lots so far leave of the position, which the base compares with its ledger."""
        held, tool = self.vida.caso.posicion.id, self.vida.caso.posicion.instrumento
        if isinstance(tool, Spot):
            return {
                "quantity": str(self.libro.balance(accounts.spot_qty(tool.asset, held))),
                "cost": str(self.libro.balance(accounts.spot_cost(tool.asset, held))),
            }
        memory = self.libro.futures.get(held)
        notional = str(memory.notional) if memory else "0"
        return {
            "contracts": memory.contracts if memory else 0,
            "margin": str(self.libro.balance(accounts.margin(held))),
            "entry_notional": notional,
            "opening_value": notional,
        }

    # the entry

    def entrar(self, a: Asentado, arranque: Arranque) -> None:
        """The lot of the entry, whole: what it takes and the cash it gives back. With something
        taken, the position begins, with its tiers and with its target or its close."""
        vida, linea = self.vida, self.paso.linea
        plan, taken = vida.caso.plan, linea.entrada_media
        events = [
            replace(e, order=vida.reserva) if getattr(e, "order", None) == plan.entrada else e
            for e in a.eventos
        ]
        times = (a.t_eco, a.t_lib, a.t_con)
        request = self._cuerpo(plan.entrada, "entrada", "propia", times, self._eventos(events))
        if taken is None:
            request["state"] = None
        else:
            start = arranque(self.conn, vida, taken, a.t_con)
            if isinstance(linea.disparo, DisparoEntrada):
                start = start | {"crossing": cruce(vida, linea.disparo)}
            request["start"] = start
            if isinstance(vida.caso.posicion.instrumento, Futuros):
                request["risk_tiers"] = _tramos(self.conn, vida)
        self.pedir("trading.settle_lot", request | {"evidence": self.evidencia()})

    def _anotar(self, said: dict[str, Any]) -> None:
        names = ("result_id", "revision", "evidence", "evidence_sha256", "available_until")
        self.pedir("trading.add_evidence", *(said[name] for name in names))

    # the revision

    def corregir(self) -> None:
        """What late evidence decided (§7.2.8). The engine numbers a revision after the last one
        that it knew; here each group of the step has taken one in between."""
        found = self.paso.revision
        self._anotar(self.evidencia())
        if found is None or found.correccion is None:
            return
        n, result = self.revision, self.vida.caso.resultado
        fix = replace(
            found.correccion, key=f"{result}:correccion:{n}", revision=n, base=self.vida.base
        )
        (record,) = self._eventos([fix])
        self.pedir("trading.apply_correction", result, n, self.vida.base, record, None)

    # the end

    def soltar(self) -> bool:
        return bool(self.pedir("trading.release_life", self.vida.reserva))

    def terminar(self, juicio: Evaluacion) -> bool:
        """The classification of the result, in a revision of the evidence that says what it
        rests on, and the release of the life if nothing keeps it. Whether it is released."""
        final = cierre.resumen(juicio, self.paso)
        if json.loads(canonico(final)) != self.vida.evidencia.get("final"):
            said = self.evidencia(final=final)
            self._anotar(said)
            n, sha = said["revision"], said["evidence_sha256"]
            asked = cierre.clasificacion(self.conn, self.vida, juicio, self.paso, n, sha)
            self.pedir("trading.classify_result", said["result_id"], n, asked)
        return juicio.criterios.f1 is not Criterio.FALLA and self.soltar()


def _tramos(conn: psycopg.Connection, vida: Vida) -> str:
    symbol, _, at = vida.tramos.rpartition("@")
    rows = conn.execute(TRAMOS, (symbol, datetime.fromisoformat(at))).fetchall()
    if not rows:
        raise CasoInvalido(f"{vida.reserva}: no tiers {vida.tramos}")
    names = ("level", "min_risk_limit", "max_risk_limit", "maintain_margin")
    tiers = [dict(zip(names, row, strict=True)) for row in rows]
    return canonico({"table_id": vida.tramos, "tiers": tiers})


def _agotados(vida: Vida, paso: Paso) -> Agotados | None:
    """The times in a row that the worlds of the life ran out of work, this step included."""
    if paso.alcance == "completos":
        return None
    if paso.alcance == "aplazados":
        return vida.agotados
    return Agotados.otra(vida.agotados, paso.vivo.hasta)


def _cambia(vida: Vida, paso: Paso) -> bool:
    """Whether the step has something to say without booking anything."""
    if vida.hasta is None:
        return False  # before the entry there is nothing to compare
    said, state = vida.evidencia, paso.vivo
    before = (said["distinta"], said["bloqueada"])
    return paso.revision is not None or before != (state.distinta, state.bloqueada)


def dar(
    conn: psycopg.Connection,
    at: datetime,
    servicio: Servicio,
    seguidor: Seguidor,
    reserva: str,
    lote: Corte | None = None,
) -> Hecho:
    """A step of a life, inside the transaction that has the account taken: up to ``lote``, the
    one of a round, or up to the last batch."""
    vida = casos.leer(conn, servicio.cuenta, reserva, servicio.modelo)
    until = lote or corte(conn, at)
    done = Hecho(reserva, revision=vida.revision)
    if until is None or vida.liberada or until.hasta > at:
        return done  # a mark ahead of the clock of the base says what is not known yet
    row = conn.execute(ULTIMO, (reserva,)).fetchone()
    last, settled, exhausted = row or (None, None, False)
    if last is not None and (until.lote < last or (until.lote == last and not exhausted)):
        return done
    if vida.hasta is not None and until.hasta <= vida.hasta:
        _llega(conn, servicio, reserva, until, settled, False)
        return done  # another batch of the same second: what it brings is of the next step
    try:
        with conn.transaction():
            return _paso(conn, at, servicio, seguidor, vida, until, settled)
    except SinTrabajo as error:
        _llega(conn, servicio, reserva, until, settled, True)
        return replace(done, hasta=until.hasta, asentada=settled, agotada=str(error))


def _llega(
    conn: psycopg.Connection,
    servicio: Servicio,
    reserva: str,
    until: Corte,
    settled: datetime | None,
    exhausted: bool,
    ends: tuple[Decimal | None, int] | None = None,
) -> None:
    """``ends``: what a step that simulated the life knows of its ends (``cierre.finales``)."""
    sql = "SELECT trading.record_step(%s, %s, %s, %s, %s, %s, %s)"
    given = (servicio.cuenta, reserva, until.lote, settled, exhausted, *(ends or (None, None)))
    _pedir(conn, sql, *given)


def _paso(
    conn: psycopg.Connection,
    at: datetime,
    servicio: Servicio,
    seguidor: Seguidor,
    vida: Vida,
    until: Corte,
    settled: datetime | None,
) -> Hecho:
    times = vida.caso.tiempos
    held = vida.caso.posicion.id
    lectura = Lectura(conn, until, vida.par)
    states = series(lectura, vida.caso.plan.t_d, times.L, held)
    supposed = frozenset(por_index(states))
    asked = Pedido(vida.caso, dudosos(states, until.hasta), supposed, vida.libros)
    feed = leer(conn, until, vida.par, vida.interes, times.L, times.V, asked)
    span = (feed.mercado, until.hasta, states)
    before = vida.vivo(feed.mercado)
    given_up = vida.renunciada is not None  # also the worlds for which there was no work
    wait = vida.agotados is not None and (given_up or vida.agotados.esperan(until.hasta))

    def play(life: Vida) -> Paso:
        if before is None:
            return iniciar(life.caso, *span)
        return avanzar(before, life.caso, *span, aplazar=wait)

    paso = play(vida)
    disparo = _nuevo_cruce(vida, paso) if before is not None else None
    if disparo is not None:
        sql = "SELECT trading.record_crossing(%s, %s)::text"
        order = _pedir(conn, sql, servicio.cuenta, Jsonb(cruce(vida, disparo)))
        vida = vida.cruzada(disparo.tramo + 1, order, at - disparo.instante)
        paso = play(vida)
    send = _Envio(conn, vida, feed, seguidor, paso)
    booked = [a for a in paso.asentados if a.efecto or a.suceso == ENTRADA]
    ended = _pedir(conn, AHORA) if booked or disparo is not None else None
    if disparo is not None:
        send.recibe(f"stop:{disparo.tramo + 1}", disparo.disponible_en)
    # What the engine processed. It never goes back: what comes late of before it does not undo it
    reached = paso.linea.procesado_hasta
    if settled is not None and (reached is None or reached < settled):
        reached = settled
    if before is None:
        if booked and paso.linea.entrada_media is not None:
            # its target, or its close, is born with the entry, and this step was played without
            # it (F5E6A-03): what follows is of the next one. The entry, booked after its step,
            # says that the life is not up to date (``life_steps.settled``)
            _llega(conn, servicio, vida.reserva, until, settled, False)
            send.entrar(booked[0], servicio.arranque)
            return Hecho(
                *(vida.reserva, until.hasta, paso, 1, send.revision),
                asentada=settled,
                calculado=ended,
            )
        if booked:  # nothing was executed: there is nothing after it
            send.entrar(booked[0], servicio.arranque)
    else:
        for asentado in booked:
            send.asentar(asentado)
        if _cambia(vida, paso) or (not booked and send.agotados != vida.agotados):
            send.corregir()
    # after what it books, and before the release: of a life that is no more there is no step
    _llega(conn, servicio, vida.reserva, until, reached, False, cierre.finales(paso))
    released = False
    if not booked and before is not None and not paso.vivo.bloqueada:
        juicio = cierre.juzgar(conn, vida, feed, states, paso)
        released = juicio is not None and send.terminar(juicio)
    elif vida.renunciada is not None and send.revision == vida.revision:
        released = at >= vida.renunciada and send.soltar()
    return Hecho(
        vida.reserva,
        until.hasta,
        paso,
        len(booked),
        send.revision,
        disparo is not None,
        released,
        reached,
        calculado=ended,
        recibidos=send.recibidos,
        desmentidos=desmentidos(lectura, vida, feed, states, paso),
        par=vida.par,
    )


def resolver(
    conn: psycopg.Connection, at: datetime, servicio: Servicio, seguidor: Seguidor, peticion: str
) -> tuple[Hecho, Corte | None, str | None]:
    """The step that a petition of the owner asks for (§7.6.6), inside the transaction that has the
    account taken: up to the last batch, read after taking it. With the batch and the end of the
    petition; None while the life has something left to process, or without a new batch."""
    row = conn.execute(PETICION, (servicio.cuenta, peticion)).fetchone()
    if row is None:
        raise CasoInvalido(f"{peticion}: no petition of the account {servicio.cuenta}")
    reserva, revision, expires, outcome = row
    until, done, asked = None, Hecho(reserva), None
    if outcome is not None:
        return done, None, outcome
    if at <= expires:
        until = corte(conn, at)
        done = dar(conn, at, servicio, seguidor, reserva, until)
        if done.paso is not None and done.revision == revision:
            life = casos.leer(conn, servicio.cuenta, reserva, servicio.modelo)
            asked = Jsonb(cierre.renuncia(conn, life, done.paso))
        elif done.revision == revision:
            return done, until, None
    sql = "SELECT trading.apply_resolution(%s, %s, %s, %s)"
    return done, until, _pedir(conn, sql, servicio.cuenta, peticion, until and until.lote, asked)


def soltar(conn: psycopg.Connection, at: datetime, cuenta: int, reserva: str) -> bool:
    """The release of a reservation that ended before anything acted (§7.5.6): a result of 0, of
    which nothing is in doubt, so that its feed is given back. Whether it is released."""
    found = next((r for r in casos.muertas(conn, cuenta) if r[0] == reserva), None)
    if found is None:
        return False
    _, result, how = found
    criteria = Criterios(Criterio.CUMPLE, Criterio.NO_APLICA, Criterio.NO_APLICA, Criterio.CUMPLE)
    nothing = Rama(huella(canonico({"grupos": [], "correcciones": []})), Decimal(0))
    text = canonico({"revision": 1, "sin_cota": False, "componentes": [], "sin_actuar": how})
    _pedir(
        conn,
        "SELECT trading.add_evidence(%s, %s, 1, %s, %s, %s)",
        *(cuenta, result, text, huella(text), at),
    )
    asked = cierre.escrita(clasificar(1, criteria, None, nothing, None), huella(text))
    _pedir(conn, "SELECT trading.classify_result(%s, %s, 1, %s)", *(cuenta, result, Jsonb(asked)))
    return bool(_pedir(conn, "SELECT trading.release_life(%s, %s)", cuenta, reserva))


__all__ = ["Arranque", "Hecho", "Servicio", "cruce", "dar", "resolver", "soltar"]
