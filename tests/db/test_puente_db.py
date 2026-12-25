"""The bridge over the base (02 §7.4 and §7.5.17), in the PostgreSQL of the CI: what the recorder,
svc-strategy, the gate and the simulator write, read by ``kbot.capa.puente`` and recorded with
``trading.record_bridge``. Rule R12 of §7.5.13.

``Puente`` writes the rows with the instants of its own world, some hours before now: the calendar
of these tests admits an evaluation with any delay. The rows of the gate and of the simulator are
only those that the bridge reads, written with the triggers off."""

from __future__ import annotations

import hashlib
import json
import random
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from itertools import zip_longest
from pathlib import Path
from typing import Any, Final
from unittest import mock

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import puente as modulo
from kbot.capa.alimento import Corte
from kbot.capa.captura import Par
from kbot.capa.puente import (
    Abierta,
    Evaluacion,
    Leido,
    Memoria,
    Pedido,
    Perdida,
    Servicio,
    evaluar_puente,
    preparar,
    recuperar,
    resolver,
    sin_decidir,
)
from kbot.capa.vidas import VidaRota
from kbot.core.clock import to_rfc3339
from kbot.puente.calendario import Calendario
from kbot.puente.gestion import Gestion, Vida
from kbot.puente.senales import (
    VIGENCIA,
    EstadoPuente,
    Evaluado,
    PuenteError,
    Referencia,
    SenalLeida,
    Version,
    clave_entrada,
)
from kbot.puente.velas import DIA, HISTORIA, EstadoMinuto, Velas, Vistas, segun
from kbot.risk.gate import Intent
from kbot.strategies.ficha import Ficha
from kbot.strategies.recorded import CandleRow, Observation, minutes_from_rows
from kbot.strategies.rules import Signal
from kbot.strategies.service import postgres, signal_row
from tests.db.huerfanas import borra_huerfanas
from tests.db.test_alimento import Connect, after, batch_after, just_before, proof
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_ciclo_db import Mesa, deep_book
from tests.db.test_ledger import book as new_book
from tests.db.test_mercado_db import Plaza
from tests.db.test_resultados import call, check
from tests.db.test_signals import PLAIN_INSERT
from tests.unit.ledger.escenarios import Libro
from tests.unit.puente.test_gestion import Gestora
from tests.unit.puente.test_velas import CARDS

pytestmark = pytest.mark.db

S: Final = timedelta(seconds=1)
MIN: Final = timedelta(minutes=1)
EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
CAL = Calendario(tolerancia=DIA, admision=DIA)
HASH = "0" * 64
SENAL = PLAIN_INSERT.replace("%(run_id)s)", "%(run_id)s, %(recorded_at)s)").replace(
    " run_id) VALUES", " run_id, recorded_at) VALUES"
)
# the status and the state of the flow of each state of a candle, and its evidence
ESTADOS: Final[Mapping[str, tuple[str, str, str | None]]] = {
    "cerrada_rest": ("datos", "S2", "vela_rest_suficiente"),
    "cerrada_cruzada": ("datos", "S1", "vela_cruzada_consistente"),
    "discrepante": ("datos", "S1", "vela_cruzada_discrepante"),
    "ausencia_sin_trades_probable": ("sin_operaciones_probable", "S1", None),
    "ausencia_no_verificable": ("sin_explicar", "S2", None),
    "abierta": ("sin_explicar", "S2", None),
}


def floor(t: datetime, step: timedelta) -> datetime:
    return EPOCH + (t - EPOCH) // step * step


def distinto(found: Any, expected: Any, where: str = "") -> str:
    """Where two values differ, for the message: the first part that is not the same."""
    parts: list[tuple[str, Any, Any]] = []
    if is_dataclass(found) and type(found) is type(expected):
        parts = [(f".{f.name}", getattr(found, f.name), getattr(expected, f.name))
                 for f in fields(found)]  # fmt: skip
    elif isinstance(found, Mapping) and isinstance(expected, Mapping):
        if found.keys() == expected.keys():
            parts = [(f"[{k}]", found[k], expected[k]) for k in found]
    elif isinstance(found, list | tuple) and isinstance(expected, list | tuple):
        parts = [(f"[{n}]", a, b) for n, (a, b) in enumerate(zip_longest(found, expected))]
    for name, a, b in parts:
        if a != b:
            return distinto(a, b, where + name)
    return f"{where} {found!r}, and not {expected!r}"


def same(what: str, found: Any, expected: Any) -> None:
    check("R12", found == expected, f"{what}: {distinto(found, expected)}")


@contextmanager
def rule(where: str) -> Iterator[None]:
    """What the bridge or the base refuses here is a failure of the rule."""
    try:
        yield
    except AssertionError as error:
        raise AssertionError(f"{error} [{where}]") from error
    except (ValueError, ArithmeticError, LookupError, VidaRota, psycopg.Error) as error:
        raise AssertionError(f"R12 | {where}: {type(error).__name__}: {error}") from error


def riesgo(commit: str, digest: str) -> str | None:
    """The version for the risk of these tests."""
    return f"{commit[:7]}+{digest[:7]}"


@dataclass
class Posicion:
    par: Par
    cantidad: D
    stop: D
    clave: str


@dataclass(frozen=True)
class Registrada:
    """What the base has of an evaluation."""

    senales: Mapping[str, str]
    efectos: list[tuple[str, str, str | None, str, datetime | None]]
    cursores: set[tuple[str, str, datetime]]
    manifiestos: Mapping[str, tuple[Any, ...]]
    elegibles: list[tuple[Par, datetime, tuple[str, ...]]]


def _instantes(found: Iterable[str]) -> tuple[datetime, ...]:
    return tuple(datetime.fromisoformat(t) for t in found)


def _pares(found: Iterable[Sequence[str]]) -> tuple[tuple[str, datetime], ...]:
    return tuple((kind, datetime.fromisoformat(t)) for kind, t in found)


def _vistas(found: Mapping[str, Any]) -> Vistas:
    return Vistas(
        *_instantes((found["desde"], found["hasta"])),
        tuple(_instantes(gap) for gap in found["huecos"]),  # type: ignore[misc]
        tuple(
            Observation(datetime.fromisoformat(at), None if m is None else D(m))
            for at, m in found["multiplicadores"]
        ),
        found["sha256"],
    )


class Puente:
    """The bridge of an account, and what the others write for it."""

    def __init__(
        self,
        admin: psycopg.Connection,
        service: psycopg.Connection,
        cards: Iterable[Ficha] = CARDS,
        calendario: Calendario = CAL,
        cuenta: int | None = None,
    ) -> None:
        self.conn, self.service = admin, service
        admin.execute("SELECT market.prepare_partitions()")
        # a signal is of nobody: with versions of its own, this bridge reads only its signals
        fichas = {(c.family, uuid.uuid4().hex * 2): c for c in cards}
        for family, digest in fichas:
            admin.execute(
                "INSERT INTO config.strategy_versions (family, params_hash, params, ficha,"
                " approved_on, approval) VALUES (%s, %s, '{}', '§12.3.4', '2026-12-24', 'prueba')"
                " ON CONFLICT DO NOTHING",
                (family, digest),
            )
        if cuenta is None:
            cuenta = new_book(admin, Libro(f"puente-{uuid.uuid4().hex}"), 1)
        self.cuenta = cuenta
        self.servicio = Servicio(
            self.cuenta, str(uuid.uuid4()), fichas, riesgo, calendario, 2 * S, 20 * S
        )
        self.memoria = Memoria()
        self.antes: Callable[[datetime], object] = lambda e: None
        # what is written, as the base has it
        self.plazas: dict[Par, Plaza] = {}
        self.multiplicadores: dict[Par, D] = {}
        self.filas: defaultdict[Par, dict[datetime, CandleRow]] = defaultdict(dict)
        self.estados: defaultdict[Par, dict[datetime, EstadoMinuto]] = defaultdict(dict)
        self.observadas: defaultdict[Par, list[tuple[Observation, datetime]]] = defaultdict(list)
        self.escritas: dict[str, SenalLeida] = {}
        # what became of what the bridge asked for
        self.terminadas: set[str] = set()
        self.en_vuelo: dict[str, tuple[SenalLeida, Intent]] = {}
        self.liberadas: dict[str, datetime] = {}
        self.abiertas: dict[str, Posicion] = {}
        self.nacidas: dict[str, Vida] = {}
        self.pares_de: dict[str, Par] = {}
        self.pedidas: dict[str, list[Intent]] = {}

    def now(self) -> datetime:
        given: datetime = call(self.conn, "SELECT clock_timestamp()")
        return given.astimezone(UTC)

    @property
    def pares(self) -> tuple[Par, ...]:
        return tuple(self.plazas)

    # --- the recorder and svc-strategy --------------------------------------------------------

    def instrumento(self, kind: str = "FUTURES") -> Par:
        plaza = Plaza(self.conn, kind)
        self.plazas[plaza.par] = plaza
        self.multiplicadores[plaza.par] = D("0.001") if kind == "FUTURES" else D(1)
        return plaza.par

    def observa(self, par: Par, seen: Observation, recorded: datetime) -> None:
        assert seen.multiplier is not None
        self.plazas[par].metadata(seen.observed_at, recorded, multiplier=seen.multiplier)
        self.observadas[par].append((seen, recorded))

    def cambiadas(self, e: datetime) -> set[Par]:
        """The instruments whose multiplier has changed, as seen in the cut of ``e``."""
        corte = self.servicio.calendario.corte(e)
        seen = {
            par: {o.multiplier for o, at in found if at <= corte}
            for par, found in self.observadas.items()
        }
        return {par for par, found in seen.items() if len(found) > 1}

    def graba(self, par: Par, minutos: Iterable[tuple[CandleRow | None, EstadoMinuto]]) -> None:
        """The minutes of one transaction of the recorder."""
        quality, candles, states = [], [], []
        for fila, estado in minutos:
            status, flow, evidence = ESTADOS[estado.candle_state]
            quality.append((*par, "trade", estado.minute, flow, 60, 0, 0, 0))
            if fila is not None:
                own = (fila.volume, fila.turnover) if flow == "S1" else (None, None)
                candles.append(
                    ("last", *par, fila.open_time, fila.open, fila.high, fila.low, fila.close,
                     fila.volume, fila.turnover, *own, fila.state, evidence, "trade", flow,
                     fila.recorded_at)
                )  # fmt: skip
                self.filas[par][fila.open_time] = fila
            series = "last" if status == "datos" else None
            states.append((*par, estado.minute, status, estado.candle_state, "trade", flow, series,
                           estado.recorded_at))  # fmt: skip
            self.estados[par][estado.minute] = estado
        with self.conn.transaction(), self.conn.cursor() as cursor:
            for table, columns, rows in (
                ("data_quality_minute", "market, symbol, channel, minute_start, flow_state,"
                 " messages, anomalies, sequence_breaks, reconnections", quality),
                ("candles", "series, market, symbol, open_time, open, high, low, close, volume,"
                 " turnover, ws_volume, ws_turnover, state, evidence, flow_channel, flow_state,"
                 " recorded_at", candles),
                ("minute_status", "market, symbol, minute_start, status, candle_state,"
                 " flow_channel, flow_state, candle_series, recorded_at", states),
            ):  # fmt: skip
                with cursor.copy(f"COPY market.{table} ({columns}) FROM STDIN") as copy:
                    for row in rows:
                        copy.write_row(row)

    def leida(
        self, senal: Signal, card: Ficha, recorded: datetime, commit: str = "a" * 40
    ) -> SenalLeida:
        (digest,) = [d for (_, d), c in self.servicio.fichas.items() if c is card]
        version = riesgo(commit, digest)
        assert version is not None
        return SenalLeida(
            str(uuid.uuid4()), senal, Version(card.family, digest, commit, version), recorded
        )

    def escribe(self, leida: SenalLeida) -> SenalLeida:
        """A signal, as svc-strategy writes it, with the instant it is recorded."""
        s, labels = leida.senal, [None if x is None else x.value for x in _etiquetas(leida.senal)]
        row = {
            "signal_id": leida.signal_id,
            "family": s.family,
            "code_commit": leida.version.code_commit,
            "params_hash": leida.version.params_hash,
            "market": s.market,
            "symbol": s.symbol,
            "timeframe": s.timeframe,
            "open_time": s.open_time,
            "direction": s.direction,
            "signal_at": s.at,
            "context_open": s.context_open,
            "context_direction": labels[0],
            "context_volatility": labels[1],
            "signal_direction": labels[2],
            "signal_volatility": labels[3],
            "levels": Jsonb(dict(s.levels)),
            "provenance": Jsonb([[a.isoformat(), b.isoformat()] for a, b in s.provenance]),
            "provenance_minutes": 15,
            "rest_only_minutes": 0,
            "run_id": uuid.uuid4(),
            "recorded_at": leida.recorded_at,
        }
        self.conn.execute(SENAL, row)
        self.escritas[leida.signal_id] = leida
        return leida

    # --- the gate and the simulator -----------------------------------------------------------

    def fabrica(self, *rows: tuple[str, Mapping[str, Any]]) -> None:
        """Rows with the instants of this world: the triggers and the foreign keys are off."""
        with self.conn.transaction():
            self.conn.execute("SET LOCAL session_replication_role = replica")
            for table, row in rows:
                marks = ", ".join(["%s"] * len(row))
                self.conn.execute(
                    f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", tuple(row.values())
                )

    def _decision(self, clave: str, at: datetime, consumable: bool) -> list[tuple[str, Any]]:
        evaluation = uuid.uuid4()
        hashes = ("snapshot_sha256", "record_sha256", "parameters_sha256", "limits_sha256",
                  "request_sha256")  # fmt: skip
        return [
            ("trading.risk_evaluations",
             {"evaluation_id": evaluation, "paper_account_id": self.cuenta, "kind": "decidir",
              "evaluated_at": at, "run_id": "prueba", "state_seq": 1, "record": "{}",
              "repeated_effects": Jsonb([]), **dict.fromkeys(hashes, HASH)}),
            ("trading.risk_decisions",
             {"intent_id": clave, "paper_account_id": self.cuenta, "evaluation_id": evaluation,
              "result": "aprobada" if consumable else "rechazada", "reason": "prueba",
              "record": "{}", "record_sha256": HASH, "dust": False, "consumable": consumable}),
        ]  # fmt: skip

    def _reserva(self, clave: str, at: datetime, position: str) -> tuple[str, list[Any]]:
        leida, intent = self.en_vuelo[clave]
        reservation, s = str(uuid.uuid4()), leida.senal
        amounts = dict.fromkeys(("exposure", "planned_risk", "cash_reserved"), D(1))
        return reservation, [
            *self._decision(clave, at, True),
            ("trading.risk_reservations",
             {"reservation_id": reservation, "intent_id": clave, "paper_account_id": self.cuenta,
              "position_id": position, "market": s.market, "symbol": s.symbol,
              "family": s.family, "strategy_version": leida.version.riesgo, "parameter_seq": 1,
              "direction": s.direction, "quantity": 9, "stop": intent.stop, "expires_at": at,
              "event_id": str(uuid.uuid4()), **amounts}),
        ]  # fmt: skip

    def _libera(self, clave: str, at: datetime) -> None:
        self.en_vuelo.pop(clave, None)
        self.liberadas[clave] = at

    def rechaza(self, clave: str, at: datetime, rng: Any = None) -> None:
        """The layer refuses the entry."""
        self.fabrica(
            ("trading.intent_refusals", {"intent_id": clave, "paper_account_id": self.cuenta,
                                         "reason": "sin_cobertura", "refused_at": at})
        )  # fmt: skip
        self._libera(clave, at)

    def deniega(self, clave: str, at: datetime, rng: Any = None) -> None:
        """The gate refuses it."""
        self.fabrica(*self._decision(clave, at, False))
        self._libera(clave, at)

    def vence(self, clave: str, at: datetime, rng: Any = None) -> None:
        """The simulator does not admit it."""
        self.fabrica(
            *self._decision(clave, at - S, True),
            ("trading.consumptions",
             {"intent_id": clave, "paper_account_id": self.cuenta, "consumable": True,
              "outcome": "vencida", "cause": "admision_vencida", "consumed_at": at,
              "latency_us": 0}),
        )  # fmt: skip
        self._libera(clave, at)

    def cancela(self, clave: str, at: datetime, rng: Any = None) -> None:
        """It is consumed, and its reservation ends without an execution."""
        reservation, rows = self._reserva(clave, at - S, f"pos-{uuid.uuid4().hex}")
        how = "cancelada" if rng is None else rng.choice(("liberada", "caducada", "cancelada"))
        self.fabrica(
            *rows,
            ("trading.consumptions",
             {"intent_id": clave, "paper_account_id": self.cuenta, "consumable": True,
              "outcome": "consumida", "consumed_at": at - S, "latency_us": 0}),
            ("trading.reservation_ends",
             {"paper_account_id": self.cuenta, "reservation_id": reservation, "outcome": how,
              "cause": "prueba", "ended_at": at, "event_id": str(uuid.uuid4())}),
        )  # fmt: skip
        self._libera(clave, at)

    def _orden(self, kind: str, at: datetime, position: str, intent: str | None) -> Any:
        order = str(uuid.uuid4())
        return order, (
            "trading.sim_orders",
            {"order_id": order, "paper_account_id": self.cuenta, "class": kind,
             "origin": str(uuid.uuid4()), "intent_id": intent, "position_id": position,
             "quantity": 1, "decided_at": at, "latency_us": 0, "acts_at": at},
        )  # fmt: skip

    def _lote(self, order: str, at: datetime) -> Any:
        before = dict.fromkeys(("economic_at", "released_at"), at - S)
        return (
            "trading.lots",
            {"order_id": order, "trigger": f"libro:{uuid.uuid4().hex}", "lot_sha256": HASH,
             "paper_account_id": self.cuenta, "kind": "limitada", "confirmation_us": 0,
             "known_at": at, "quantity": 1, "lot": "{}", "request_sha256": HASH, **before},
        )  # fmt: skip

    def _estado(self, position: str, status: str, quantity: D) -> list[Any]:
        """Another state of a position; of Spot, what it has is in the ledger."""
        seq = call(
            self.conn,
            "SELECT count(*) + 1 FROM trading.position_states"
            " WHERE paper_account_id = %s AND position_id = %s",
            self.cuenta,
            position,
        )
        par, held = self.pares_de[position], self.abiertas.get(position)
        futures = par[0] == "FUTURES"
        rows: list[Any] = [
            ("trading.position_states",
             {"paper_account_id": self.cuenta, "position_id": position, "seq": seq,
              "status": status, "contracts": quantity if futures else None}),
        ]  # fmt: skip
        if not futures:
            asset = par[1].partition("-")[0]
            key = f"spot_qty:{asset}:{position}"
            if held is None:  # and what it cost, that is no quantity
                cost = f"spot_cost:{asset}:{position}"
                rows += [
                    ("ledger.accounts",
                     {"paper_account_id": self.cuenta, "kind": kind, "asset": asset,
                      "position_id": position, "unit": unit, "key": k})
                    for kind, unit, k in (("spot_qty", asset, key), ("spot_cost", "USDT", cost))
                ]  # fmt: skip
                rows.append(("ledger.postings", {"_key": cost, "unit": "USDT", "amount": D(700)}))
            amount = quantity - (D(0) if held is None else held.cantidad)
            rows.append(("ledger.postings", {"_key": key, "unit": asset, "amount": amount}))
        return rows

    def _apunta(self, rows: Iterable[tuple[str, Mapping[str, Any]]]) -> None:
        """``fabrica``, with the account of a posting by its key."""
        for table, row in rows:
            if "_key" in row:
                account = call(
                    self.conn,
                    "SELECT ledger_account_id FROM ledger.accounts"
                    " WHERE paper_account_id = %s AND key = %s",
                    self.cuenta,
                    row["_key"],
                )
                row = {k: v for k, v in row.items() if k != "_key"} | {
                    "event_id": str(uuid.uuid4()), "ordinal": 1, "line": 0, "label": "cuenta",
                    "ledger_account_id": account, "paper_account_id": self.cuenta,
                }  # fmt: skip
            self.fabrica((table, row))

    def abre(self, clave: str, at: datetime, rng: Any = None, **born: Any) -> str:
        """The entry executes: a position, which may be born with its close asked for."""
        leida, intent = self.en_vuelo[clave]
        position, s, par = f"pos-{uuid.uuid4().hex}", leida.senal, _par(leida.senal)
        reservation, rows = self._reserva(clave, at - S, position)
        assert intent.stop is not None
        stop = born.get("stop") or D(str(round(float(intent.stop), 2)))
        quantity = born.get("quantity") or D(3 if rng is None else rng.randrange(1, 5))
        interest = call(
            self.conn, "SELECT interest_id FROM trading.intents WHERE intent_id = %s", clave
        )
        entry, order = self._orden("entrada", at - S, position, clave)
        self.pares_de[position] = par
        self._apunta([
            *rows,
            ("trading.reservation_ends",
             {"paper_account_id": self.cuenta, "reservation_id": reservation,
              "outcome": "ejecutada", "cause": "prueba", "ended_at": at}),
            ("trading.paper_positions",
             {"paper_account_id": self.cuenta, "position_id": position,
              "reservation_id": reservation, "market": s.market, "symbol": s.symbol,
              "family": s.family, "strategy_version": leida.version.riesgo, "parameter_seq": 1,
              "direction": s.direction, "opened_at": at,
              "risk_tiers": "[]" if s.market == "FUTURES" else None,
              "correlation_id": leida.signal_id, "interest_id": interest}),
            order,
            self._lote(entry, at),
            ("trading.position_stops",
             {"paper_account_id": self.cuenta, "position_id": position, "seq": 1, "stop": stop,
              "source": "prueba", "in_force_at": at}),
            *self._estado(position, "abierta", quantity),
        ])  # fmt: skip
        cierre = born.get("cierre", rng is not None and rng.random() < 0.15)
        key = f"cierre:{position}:objetivo_pasado" if cierre else None
        if key is not None:
            self.fabrica(
                ("trading.bridge_effects",
                 {"paper_account_id": self.cuenta, "kind": "cierre", "key": key,
                  "position_id": position, "request": "{}", "request_sha256": HASH})
            )  # fmt: skip
        self.en_vuelo.pop(clave)
        self.abiertas[position] = Posicion(par, quantity, stop, clave)
        self.nacidas[position] = Vida(position, leida, floor(at, MIN), frozenset(), key)
        return position

    def cierra(self, position: str, at: datetime) -> None:
        """Its last lot, after another one, and its last state."""
        found = self.abiertas[position]
        (first, one), (last, other) = (
            self._orden("salida", at - S, position, str(uuid.uuid4())) for _ in range(2)
        )
        self._apunta([
            one, other, self._lote(first, at - 5 * S), self._lote(last, at),
            *self._estado(position, "cerrada", D(0)),
        ])  # fmt: skip
        self._libera(found.clave, at)
        del self.abiertas[position]

    def recorta(self, position: str, quantity: D) -> None:
        self._apunta(self._estado(position, "abierta", quantity))
        self.abiertas[position].cantidad = quantity

    def mueve(self, position: str, stop: D, intent: str, at: datetime) -> None:
        seq = call(
            self.conn,
            "SELECT count(*) + 1 FROM trading.position_stops"
            " WHERE paper_account_id = %s AND position_id = %s",
            self.cuenta,
            position,
        )
        self.fabrica(
            ("trading.position_stops",
             {"paper_account_id": self.cuenta, "position_id": position, "seq": seq, "stop": stop,
              "source": "prueba", "intent_id": intent, "in_force_at": at})
        )  # fmt: skip
        self.abiertas[position].stop = stop

    def pide(self, out: Evaluado, gestiones: Mapping[str, Gestion]) -> None:
        """What an evaluation asked for is on its way."""
        for entrada in out.entradas:
            signal_id = entrada.intent.signal_id
            assert signal_id is not None
            self.en_vuelo[entrada.clave] = (self.escritas[signal_id], entrada.intent)
        for position, gestion in gestiones.items():
            self.pedidas.setdefault(position, []).extend(x.intent for x in gestion.efectos)

    # --- its process --------------------------------------------------------------------------

    def prepara(self, e: datetime, pares: Iterable[Par] = ()) -> int:
        """Until nothing is left to load: the passes it takes."""
        self.antes(e)
        for passes in range(1, 100):
            self.memoria, left = preparar(self.service, self.servicio, self.memoria, e, pares)
            if not left:
                return passes
        raise AssertionError("R12 | the preparation never ends")

    def evalua(self, e: datetime) -> Evaluacion | Perdida:
        self.antes(e)
        self.memoria, done = evaluar_puente(self.service, self.servicio, self.memoria, e)
        return done

    def falla(self, e: datetime) -> None:
        """The transaction of an evaluation fails at its end: nothing of it is left."""
        with mock.patch.object(modulo, "REGISTRAR", "SELECT 1 / (0 * %s), %s"):
            try:
                self.antes(e)
                evaluar_puente(self.service, self.servicio, self.memoria, e)
            except psycopg.errors.DivisionByZero:
                pass
        check("R12", not self.hay(e), "a transaction that failed left its evaluation")

    def reinicia(self) -> None:
        self.memoria = Memoria()
        self.servicio = replace(self.servicio, run_id=str(uuid.uuid4()))

    def recupera(self) -> Memoria:
        with self.service.transaction():
            self.service.execute("SET LOCAL TimeZone = 'UTC'")
            return recuperar(self.service, self.servicio, Memoria())

    # --- what the base has --------------------------------------------------------------------

    def hay(self, e: datetime) -> bool:
        return bool(
            call(
                self.conn,
                "SELECT EXISTS (SELECT 1 FROM trading.bridge_evaluations"
                " WHERE paper_account_id = %s AND evaluated_at = %s)",
                self.cuenta,
                e,
            )
        )

    def registrada(self, e: datetime) -> Registrada:
        given = (self.cuenta, e)
        where = "paper_account_id = %s AND evaluated_at = %s"
        body = json.loads(
            call(self.conn, f"SELECT body FROM trading.bridge_evaluations WHERE {where}", *given)
        )
        return Registrada(
            dict(
                self.conn.execute(
                    "SELECT signal_id::text, state FROM trading.bridge_signal_states"
                    f" WHERE {where}",
                    given,
                ).fetchall()
            ),
            self.conn.execute(
                "SELECT b.kind, b.key, b.position_id, b.request, i.deadline"
                " FROM trading.bridge_effects b JOIN trading.intents i ON i.intent_id = b.key"
                " WHERE b.paper_account_id = %s AND b.evaluated_at = %s ORDER BY b.seq",
                given,
            ).fetchall(),
            set(
                self.conn.execute(
                    "SELECT position_id, kind, open_time FROM trading.bridge_cursors"
                    f" WHERE {where}",
                    given,
                ).fetchall()
            ),
            {
                position: (
                    _instantes(found["faltan"]),
                    _pares(found["comprobadas"]),
                    _pares(found["sin_precio"]),
                    None
                    if found["vistas"] is None
                    else (_vistas(found["vistas"]).huecos, found["vistas"]["sha256"]),
                )
                for position, found in self.manifiestos(e).items()
            },
            [
                ((x["market"], x["symbol"]), datetime.fromisoformat(x["x"]), tuple(x["senales"]))
                for x in body["elegibles"]
            ],
        )

    def manifiestos(self, e: datetime) -> dict[str, Any]:
        rows = self.conn.execute(
            "SELECT position_id, manifest FROM trading.bridge_readings"
            " WHERE paper_account_id = %s AND evaluated_at = %s",
            (self.cuenta, e),
        )
        return {position: json.loads(text) for position, text in rows}

    def interes(self) -> None:
        """A signal keeps its instrument recorded while it waits, and only then."""
        assert self.memoria.estado is not None
        raised = self.conn.execute(
            "SELECT split_part(a.owner, ':', 3) FROM market.feed_interest a"
            " WHERE a.kind = 'alta' AND a.reason = 'senal' AND split_part(a.owner, ':', 2) = %s"
            " AND NOT EXISTS (SELECT 1 FROM market.feed_interest b WHERE b.alta = a.interest_id)",
            (str(self.cuenta),),
        ).fetchall()
        same("the interests of the signals", {s for (s,) in raised},
             set(self.memoria.estado.pendientes))  # fmt: skip


def _par(senal: Signal) -> Par:
    return senal.market, senal.symbol


def _etiquetas(senal: Signal) -> tuple[Any, ...]:
    return (*senal.context_regime, *senal.signal_regime)


def repite(puente: Puente) -> None:
    """Every evaluation again, from its record and the rows that there are now: the request that
    the base has the hash of (P8)."""
    antes = Memoria(estado=EstadoPuente())
    rows = puente.conn.execute(
        "SELECT evaluated_at, body, request_sha256 FROM trading.bridge_evaluations"
        " WHERE paper_account_id = %s ORDER BY evaluated_at",
        (puente.cuenta,),
    ).fetchall()
    for e, text, stored in rows:
        body = json.loads(text)
        servicio = _servicio(puente, body)
        assert antes.estado is not None
        senales = tuple(puente.escritas[i] for i in body["senales"])
        abiertas = tuple(
            Abierta(p["position_id"], puente.pares_de[p["position_id"]], D(p["cantidad"]),
                    D(p["stop"]))
            for p in body["posiciones"]
        )  # fmt: skip
        corte = datetime.fromisoformat(body["corte"])
        seen: defaultdict[Par, list[Vistas]] = defaultdict(list)
        gone: defaultdict[Par, set[datetime]] = defaultdict(set)
        for found in body["velas"]:
            par = found["market"], found["symbol"]
            seen[par] += [_vistas(v) for v in found["vistas"]]
            gone[par].update(_instantes(found["faltan"]))
        for position, found in puente.manifiestos(e).items():
            par = puente.pares_de[position]
            seen[par] += [_vistas(v) for v in (found["vistas"],) if v is not None]
            gone[par].update(_instantes(found["faltan"]))
        pares = {_par(s.senal) for s in (*antes.estado.pendientes.values(), *senales)}
        pares |= {a.par for a in abiertas}
        velas = {
            par: segun(
                Velas(*par, min((v.desde for v in seen[par]), default=floor(corte, DIA) - DIA), ()),
                seen[par],
                gone[par],
                puente.filas[par].values(),
                puente.estados[par].values(),
                corte,
            )
            for par in pares
        }
        vidas = {
            a.position_id: antes.vidas.get(a.position_id, puente.nacidas[a.position_id])
            for a in abiertas
        }
        leido = Leido(
            datetime.fromisoformat(body["e"]),
            datetime.fromisoformat(body["rho"]),
            senales,
            tuple(body["sin_cargar"]),
            abiertas,
            {x["clave"]: datetime.fromisoformat(x["hasta"]) for x in body["liberaciones"]},
            None
            if body["lote"] is None
            else Corte(body["lote"]["batch_id"], datetime.fromisoformat(body["lote"]["hasta"])),
            {
                (r["market"], r["symbol"]): (
                    Referencia(D(r["precio"]), *_instantes((r["tau"], r["t_lib"])))
                    if "precio" in r
                    else None,
                    r["motivo"],
                )
                for r in body["referencias"]
            },
        )
        again = resolver(servicio, Memoria(velas, antes.estado, vidas), leido)
        given = call(
            puente.conn,
            "SELECT encode(sha256(convert_to(%s::jsonb::text, 'UTF8')), 'hex')",
            Jsonb(again.solicitud),
        )
        same(f"the request of {e}, from its record", given, stored)
        antes = Memoria(
            {}, again.evaluado.estado,
            {p: replace(g.vida, efectos=()) for p, g in again.gestiones.items()},
        )  # fmt: skip


def _servicio(puente: Puente, body: Mapping[str, Any]) -> Servicio:
    """The service of a record: its process and its conventions."""
    given = {name: timedelta(microseconds=us) for name, us in body["convenciones_us"].items()}
    L, V = given.pop("L"), given.pop("V")
    return replace(puente.servicio, run_id=body["run_id"], calendario=Calendario(**given), L=L, V=V)


# --- a scene that the test writes minute by minute ------------------------------------------------


class Escena(Puente):
    """A bridge with one card that does what the test says (``Gestora``), and an instrument that
    has been at 99 for half an hour when ``t0`` begins."""

    def __init__(
        self, admin: psycopg.Connection, service: psycopg.Connection, kind: str = "FUTURES"
    ) -> None:
        self.card = Gestora()
        super().__init__(admin, service, (self.card,))
        self.t0 = floor(self.now(), 5 * MIN) - timedelta(hours=3)
        self.par = self.quieto(kind)

    def t(self, minutes: float = 0, seconds: float = 0) -> datetime:
        return self.t0 + minutes * MIN + seconds * S

    def quieto(self, kind: str = "FUTURES") -> Par:
        par = self.instrumento(kind)
        self.observa(par, Observation(self.t(-60), self.multiplicadores[par]), self.t(-60))
        self.pasan(range(-30, 5), par=par)
        return par

    def pasan(
        self,
        minutes: Iterable[int],
        *closes: str | None,
        par: Par | None = None,
        recorded: float = 2,
    ) -> None:
        """Minutes recorded some seconds after their end, and their states a second later. They
        close at 99 if nothing is said, and have no row with None."""
        rows: list[tuple[CandleRow | None, EstadoMinuto]] = []
        for n, close in zip_longest(minutes, closes, fillvalue="99"):
            opened = self.t(int(n))
            known = opened + MIN + recorded * S
            if close is None:
                rows.append((None, EstadoMinuto(opened, "ausencia_no_verificable", known + S)))
                continue
            c = D(close)
            fila = CandleRow(opened, c, c + 1, c - 1, c, D(1), D(100), "cerrada_rest", known)
            rows.append((fila, EstadoMinuto(opened, "cerrada_rest", known + S)))
        self.graba(par or self.par, rows)

    def senal(
        self,
        par: Par | None = None,
        opened: float = 0,
        d: int = 1,
        level: float = 100.0,
        written: float = 20,
        recorded: float = 1,
        commit: str = "a" * 40,
    ) -> SenalLeida:
        """The signal of the 5m candle that opens in the minute ``opened``, ``written`` seconds
        after its end."""
        start = self.t(opened)
        at = start + 5 * MIN + written * S
        signal = Signal(
            self.card.family,
            *(par or self.par),
            "5m",
            start,
            d,
            at,
            start,
            (("atr", 1.0), ("disparo", level)),
            (None, None),
            (None, None),
            ((start, start + 5 * MIN),),
        )
        return self.escribe(self.leida(signal, self.card, at + recorded * S, commit))

    def paso(self, minutes: float, seconds: float = 0, prepara: bool = True) -> Evaluacion:
        """An evaluation that counts."""
        e = self.t(minutes, seconds)
        with rule(str(e)):
            if prepara:
                self.prepara(e)
            done = self.evalua(e)
        check("R12", isinstance(done, Evaluacion), f"{e}: {done}")
        assert isinstance(done, Evaluacion)
        return done

    def estados_de(self, done: Evaluacion) -> dict[str, str]:
        return {r.signal_id: r.estado for r in done.resultados}

    def pedida(self, leida: SenalLeida) -> str:
        """The entry of a decided signal is on its way."""
        clave = clave_entrada(leida.signal_id)
        text = call(self.conn, "SELECT request FROM trading.intents WHERE intent_id = %s", clave)
        found = json.loads(text)
        senal, version = leida.senal, leida.version
        intent = Intent(
            intent_id=clave,
            kind="entrada",
            origin="estrategia",
            created_at=self.now(),
            family=version.family,
            strategy_version=version.riesgo,
            signal_id=leida.signal_id,
            symbol=senal.symbol,
            direction=senal.direction,
            stop=D(found["stop"]),
        )
        self.en_vuelo[clave] = leida, intent
        return clave

    def entra(self, quantity: str = "3") -> tuple[SenalLeida, str]:
        """A signal that fires in the minute 6, at 101, and its position, opened at 7:40 with the
        stop at 100."""
        leida = self.senal()
        self.pasan(range(5, 7), "99", "101")
        done = self.paso(7, 30)
        same("the signal", self.estados_de(done), {leida.signal_id: "decidida"})
        return leida, self.abre(self.pedida(leida), self.t(7, 40), quantity=D(quantity))


@pytest.fixture(autouse=True, scope="module")
def sin_huerfanas(connect: Connect) -> Iterator[None]:
    """What these tests make up does not stay in the base: a restore would refuse it."""
    yield
    with connect("postgres") as conn:
        borra_huerfanas(conn)


@pytest.fixture
def precio(monkeypatch: pytest.MonkeyPatch) -> dict[Any, Any]:
    """P_ref without a feed: 101, or what the test says of an instrument. ``pedidos`` has what
    was asked for."""
    said: dict[Any, Any] = {"pedidos": []}
    lote = Corte(7, datetime(2026, 12, 24, tzinfo=UTC))

    def corte(conn: psycopg.Connection, at: datetime) -> Corte | None:
        said["rho"] = at
        return said.get("lote", lote)

    def referencia(conn: psycopg.Connection, corte: Corte, par: Par, L: Any, V: Any) -> Any:
        said["pedidos"].append((corte, par, L, V))
        return said.get(par, (Referencia(D(101), lote.hasta - S, lote.hasta), None))

    monkeypatch.setattr(modulo.alimento, "corte", corte)
    monkeypatch.setattr(modulo.alimento, "referencia", referencia)
    return said


@pytest.fixture
def servicio_riesgo(connect: Connect) -> Iterator[psycopg.Connection]:
    with connect("kbot_risk") as conn:
        yield conn


def cuerpo(p: Puente, e: datetime) -> dict[str, Any]:
    found: dict[str, Any] = json.loads(
        call(
            p.conn,
            "SELECT body FROM trading.bridge_evaluations"
            " WHERE paper_account_id = %s AND evaluated_at = %s",
            p.cuenta,
            e,
        )
    )
    return found


# --- the signals ----------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["FUTURES", "SPOT"])
def test_a_signal_waits_and_asks_for_its_entry(
    admin: psycopg.Connection,
    servicio_riesgo: psycopg.Connection,
    precio: dict[Any, Any],
    kind: str,
) -> None:
    p = Escena(admin, servicio_riesgo, kind)
    s = p.senal()
    p.pasan([5])
    done = p.paso(6, 30)
    same("a signal without a decision", (done.resultados, done.pedidos, done.sin_cargar),
         ((), (), ()))  # fmt: skip
    same("its state", p.registrada(done.e).senales, {s.signal_id: "pendiente"})
    same("P_ref without anything to judge", precio["pedidos"], [])
    p.interes()
    # it closes at 101 in the minute 6: known at 7:03, and judged in the first cut from then on
    p.pasan([6], "101")
    done = p.paso(7, 30)
    x, clave = p.t(7, 3), f"entrada:{s.signal_id}"
    (r,) = done.resultados
    same("the decision", (r.signal_id, r.estado, r.d, r.juicio, r.r_est),
         (s.signal_id, "decidida", x, done.e, D(1)))  # fmt: skip
    has = p.registrada(done.e)
    same("its state", has.senales, {s.signal_id: "decidida"})
    ((what, key, position, request, deadline),) = has.efectos
    same("the effect", (what, key, position, deadline), ("entrada", clave, None, CAL.plazo(x)))
    same("the entry", {k: v for k, v in json.loads(request).items() if v is not None}, {
        "intent_id": clave, "kind": "entrada", "origin": "estrategia", "direction": 1,
        "created_at": to_rfc3339(done.rho), "family": "tendencia", "signal_id": s.signal_id,
        "strategy_version": s.version.riesgo, "symbol": p.par[1], "stop": "100",
    })  # fmt: skip
    sha = hashlib.sha256(request.encode()).hexdigest()
    same("what the gate is asked", done.pedidos, (Pedido("entrada", clave, sha),))
    same("P_ref", (precio["rho"], [x[1:] for x in precio["pedidos"]]),
         (done.rho, [(p.par, 2 * S, 20 * S)]))  # fmt: skip
    same("what is still to be decided", sin_decidir(servicio_riesgo, p.cuenta), done.pedidos)
    p.interes()
    # and nothing else, ever
    p.pasan([7], "102")
    done = p.paso(8, 30)
    same("after its decision", (done.resultados, done.pedidos, p.registrada(done.e).senales),
         ((), (), {}))  # fmt: skip
    p.rechaza(p.pedida(s), p.t(8, 40))
    same("once it is refused", sin_decidir(servicio_riesgo, p.cuenta), ())
    # another process does not have it waiting again
    p.reinicia()
    done = p.paso(8, 45)
    same("after a restart", (done.resultados, p.registrada(done.e).senales), ((), {}))
    repite(p)


def test_without_p_ref_there_is_no_entry_and_the_record_says_why(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    s = p.senal()
    p.pasan([5, 6], "99", "101")
    precio[p.par] = (None, "sin_progreso")
    done = p.paso(7, 30)
    same("the state", p.estados_de(done), {s.signal_id: "sin_referencia"})
    same("the record", cuerpo(p, done.e)["referencias"],
         [{"market": p.par[0], "symbol": p.par[1], "motivo": "sin_progreso"}])  # fmt: skip
    # and without any batch of the feed
    other = p.senal(opened=5)
    p.pasan(range(7, 12), "99", "99", "99", "99", "101")
    precio["lote"] = None
    done = p.paso(12, 30)
    same("the state", p.estados_de(done), {other.signal_id: "sin_referencia"})
    body = cuerpo(p, done.e)
    same("the record", (body["lote"], body["referencias"][0]["motivo"]), (None, "sin_lote"))
    repite(p)


def test_a_new_signal_waits_unread_until_its_candles_are_loaded(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    p.prepara(p.t(6, 15))
    in_time, late = p.senal(), p.senal(p.quieto())
    for par in p.pares:
        p.pasan([5], par=par)
    done = p.paso(6, 15, prepara=False)
    same("what is left", done.sin_cargar, tuple(sorted((in_time.signal_id, late.signal_id))))
    same("the record", cuerpo(p, done.e)["sin_cargar"], list(done.sin_cargar))
    same("their states", p.registrada(done.e).senales, {})
    # one of them is loaded for the evaluation of its decision, and the other after it
    for par in p.pares:
        p.pasan([6], "101", par=par)
    p.antes(p.t(7, 30))
    p.memoria, left = preparar(p.service, p.servicio, p.memoria, p.t(7, 30))
    same("what is still to be loaded", left, 1)
    (first,) = p.memoria.velas
    done = p.paso(7, 30, prepara=False)
    now, then = (in_time, late) if first == p.par else (late, in_time)
    same("the states", p.estados_de(done), {now.signal_id: "decidida"})
    same("what is left", done.sin_cargar, (then.signal_id,))
    done = p.paso(7, 45)
    same("the states", p.estados_de(done), {then.signal_id: "tarde"})
    repite(p)


def test_a_row_confirmed_late_is_seen_by_the_next_evaluation(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """Its ``recorded_at`` is of before the cut, and the evaluation did not see it."""
    p = Escena(admin, servicio_riesgo)
    s = p.senal()
    p.pasan([5])
    done = p.paso(7, 30)
    ((where, gone),) = [(v["market"], v["faltan"]) for v in cuerpo(p, done.e)["velas"]]
    same("what was missing", (where, _instantes(gone)), (p.par[0], (p.t(6),)))
    p.pasan([6], "101")
    done = p.paso(7, 45)
    (r,) = done.resultados
    same("its decision", (r.signal_id, r.estado, r.d, r.juicio),
         (s.signal_id, "tarde", p.t(7, 3), p.t(7, 30)))  # fmt: skip
    # the first candle of its walk that is still to be known, whatever the decision
    same("what was missing", [_instantes(v["faltan"]) for v in cuerpo(p, done.e)["velas"]],
         [(p.t(7),)])  # fmt: skip
    same("P_ref for a decision that is not judged", precio["pedidos"], [])
    repite(p)


@pytest.mark.parametrize(("counted", "state"), [(True, "tarde"), (False, "no_evaluada")])
def test_a_decision_known_late_says_whether_its_evaluation_counted(
    admin: psycopg.Connection,
    servicio_riesgo: psycopg.Connection,
    precio: dict[Any, Any],
    counted: bool,
    state: str,
) -> None:
    """Also after a restart: the evaluations that counted are the ones of the base."""
    p = Escena(admin, servicio_riesgo)
    s = p.senal()
    p.pasan([5])
    p.paso(7, 15)
    if counted:
        p.paso(7, 30)
    p.pasan([6], "101")
    p.reinicia()
    done = p.paso(7, 45)
    same("its state", p.estados_de(done), {s.signal_id: state})
    repite(p)


def test_what_other_account_read_is_read_too(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """Two accounts with the same cards: each one has its own signals, and its own state."""
    p, other = Escena(admin, servicio_riesgo), Escena(admin, servicio_riesgo)
    other.servicio = replace(other.servicio, fichas=p.servicio.fichas)
    s = p.senal()
    p.pasan([5])
    for one in (other, p):
        with rule("the evaluation of each one"):
            one.prepara(p.t(6, 30))
            one.evalua(p.t(6, 30))
        same("the signals read", one.registrada(p.t(6, 30)).senales, {s.signal_id: "pendiente"})
    second = p.senal(commit="b" * 40, recorded=40)
    other.prepara(p.t(6, 45))
    other.evalua(p.t(6, 45))
    for one, waiting in ((p, {s.signal_id}), (other, {s.signal_id, second.signal_id})):
        with rule("what waits"):
            found = one.recupera().estado
        assert found is not None
        same("what waits", set(found.pendientes), waiting)


def test_which_signals_an_evaluation_reads(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """Those of its cards, written by the cut, of the last 73 hours, and once."""
    p, other = Escena(admin, servicio_riesgo), Escena(admin, servicio_riesgo)
    p.pasan([5])
    e, back = p.t(10, 30), 73 * 60
    foreign, corte = other.senal(), CAL.corte(e)
    old, first = p.senal(opened=-back, written=15), p.senal(opened=5 - back, written=15)
    now = p.senal(recorded=(corte - p.t(5, 20)) / S)
    after = p.senal(commit="b" * 40, recorded=(corte - p.t(5, 20)) / S + 1e-6)
    same("the oldest that fits", (first.senal.at, old.senal.at < first.senal.at),
         (corte - VIGENCIA, True))  # fmt: skip
    p.paso(10, 30)
    read = p.registrada(e).senales
    same("the signals read", read, dict.fromkeys((first.signal_id, now.signal_id), "pendiente"))
    done = p.paso(10, 45)
    found = p.registrada(done.e).senales
    same("the signal read", {s for s, state in found.items() if state == "pendiente"},
         {after.signal_id})  # fmt: skip
    check("R12", foreign.signal_id not in {*read, *found}, "the signal of another card is read")
    repite(p)


def test_a_signal_without_a_version_for_the_risk_is_left_unread(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    known, unknown = p.senal(), p.senal(commit="f" * 40)
    whole = p.servicio
    p.servicio = replace(
        whole, version=lambda commit, digest: None if commit[0] == "f" else riesgo(commit, digest)
    )
    p.pasan([5])
    done = p.paso(6, 30)
    same("what is left", done.sin_cargar, (unknown.signal_id,))
    same("the states", p.registrada(done.e).senales, {known.signal_id: "pendiente"})
    p.servicio = whole
    done = p.paso(6, 45)
    same("the states", p.registrada(done.e).senales, {unknown.signal_id: "pendiente"})
    # one that waits is not forgotten because its version is not known any more
    p.servicio = replace(whole, version=lambda commit, digest: None)
    p.memoria = Memoria()
    with pytest.raises(PuenteError, match="without a version for the risk"):
        p.prepara(p.t(7))
        raise AssertionError("R12 | the signals that wait are lost")
    p.servicio = whole
    repite(p)


# --- the evaluations that are lost ----------------------------------------------------------------


def test_a_lost_evaluation_says_why_and_writes_nothing(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    p.senal()
    p.pasan([5])

    def lost(e: datetime, reason: str, written: bool = False) -> None:
        before = p.memoria
        with rule(f"{e}, lost by {reason}"):
            done = p.evalua(e)
        check("R12", isinstance(done, Perdida), f"{e}: {done}, and not lost by {reason}")
        assert isinstance(done, Perdida)
        same("why", (done.e, done.motivo), (e, reason))
        check("R12", p.memoria is before, f"{reason}: the memory is another one")
        same(f"{reason}: what it wrote", p.hay(e), written)

    lost(p.t(6, 30), "sin_estado")  # nothing was prepared
    p.prepara(p.t(6, 30))
    lost(floor(p.now(), 15 * S) + MIN, "pronto")
    whole = p.servicio
    p.servicio = replace(whole, calendario=Calendario(admision=DIA))
    lost(p.t(6, 30), "fuera_de_plazo")
    p.servicio = whole
    p.paso(6, 30, prepara=False)
    lost(p.t(6, 30), "ya_evaluada", written=True)
    lost(p.t(6, 15), "ya_evaluada")
    # another process makes the next one
    mine, p.memoria = p.memoria, Memoria()
    p.paso(6, 45)
    theirs, p.memoria = p.memoria, mine
    lost(p.t(7), "sin_estado")
    # and its state without its candles
    p.memoria = replace(theirs, velas={})
    lost(p.t(7), "sin_cargar")
    # the process that was left behind takes the state of the base
    p.memoria = mine
    p.paso(7)
    # nor is a memory of more than an hour ago brought up with the account taken
    p.pasan(range(6, 68))
    lost(p.t(67, 15), "sin_cargar")
    done = p.paso(67, prepara=False)
    same("and one of an hour ago", list(p.estados_de(done).values()), ["caduca_sin_disparo"])
    repite(p)


def test_a_life_whose_candles_are_not_up_to_date_loses_the_evaluation(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    p.entra()
    p.pasan(range(7, 75))
    lost = p.evalua(p.t(75, 30))
    check("R12", isinstance(lost, Perdida) and lost.motivo == "sin_cargar", f"{lost}")
    p.paso(75, 30)
    repite(p)


def test_what_came_after_it_was_prepared_is_read_with_the_account(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """Of the lives and of the signals that nobody had read."""
    p = Escena(admin, servicio_riesgo)
    _, position = p.entra()
    other = p.quieto()
    p.card._invalid.add(p.t(5))
    p.pasan(range(7, 10), "102", "102", "102")
    s = p.senal(other, recorded=(p.t(10, 5) - p.t(5, 20)) / S)
    p.prepara(p.t(10), [other])
    with rule("what came after it was prepared"):
        done = p.evalua(p.t(10, 30))
    assert isinstance(done, Evaluacion)
    same("the close of the life", [x.clase for x in done.pedidos], ["cierre"])
    same("the signal", p.registrada(done.e).senales, {s.signal_id: "pendiente"})
    same("the life", {x[0] for x in p.registrada(done.e).cursores}, {position})
    repite(p)


# --- the lives ------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["FUTURES", "SPOT"])
def test_a_life_is_looked_at_once_with_what_is_left_of_it(
    admin: psycopg.Connection,
    servicio_riesgo: psycopg.Connection,
    precio: dict[Any, Any],
    kind: str,
) -> None:
    p = Escena(admin, servicio_riesgo, kind)
    s, position = p.entra("4")
    # the candle of 5 to 10 is the first that ends after its entry: it trails to 100.5
    p.card._trail[p.t(5)] = 100.5
    p.pasan(range(7, 10), "102", "102", "102")
    done = p.paso(10, 30)
    has = p.registrada(done.e)
    looked = {(position, kind_, p.t(5)) for kind_ in ("invalidacion", "arrastre")}
    same("the candles looked at", has.cursores, looked)
    ((what, key, of, request, deadline),) = has.efectos
    same("the effect", (what, of, deadline), ("acercar_stop", position, None))
    found = json.loads(request)
    same("the new stop", (found["new_stop"], found["quantity"], found["signal_id"]),
         ("100.5", None, s.signal_id))  # fmt: skip
    same("what the gate is asked", [(x.clase, x.clave) for x in done.pedidos], [(what, key)])
    # with that stop in force, and one part sold
    p.mueve(position, D("100.5"), key, p.t(10, 40))
    p.recorta(position, D(3))
    p.card._trail[p.t(10)] = 100.5  # no closer
    p.pasan(range(10, 15), *["102"] * 5)
    done = p.paso(15, 30)
    has = p.registrada(done.e)
    same("the effects", has.efectos, [])
    same("the candles looked at", {opened for _, _, opened in has.cursores}, {p.t(10)})
    same("the life", cuerpo(p, done.e)["posiciones"],
         [{"position_id": position, "cantidad": "3", "stop": "100.5", "causas": []}])  # fmt: skip
    # another process asks for the close of what is left, and it is not asked again
    p.card._invalid.add(p.t(15))
    p.pasan(range(15, 20), *["102"] * 5)
    p.reinicia()
    done = p.paso(20, 30)
    ((what, key, of, request, _),) = p.registrada(done.e).efectos
    same("the close", (what, key, of), ("cierre", f"cierre:{position}:invalidacion:"
         f"{key.rpartition(':invalidacion:')[2]}", position))  # fmt: skip
    same("its quantity", json.loads(request)["quantity"], "3")
    p.reinicia()
    p.card._invalid.add(p.t(20))
    p.pasan(range(20, 25), *["102"] * 5)
    done = p.paso(25, 30)
    has = p.registrada(done.e)
    same("the effects of a life that is closing", has.efectos, [])
    same("the candles looked at", {opened for _, _, opened in has.cursores}, {p.t(20)})
    repite(p)


def test_a_candle_with_a_minute_missing_waits_for_it(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    _, position = p.entra()
    p.card._invalid.add(p.t(5))
    p.pasan([7, 8], "102", "102")
    done = p.paso(10, 30)
    has = p.registrada(done.e)
    same("the candles looked at", (has.cursores, has.efectos), (set(), []))
    same("what is missing", has.manifiestos, {position: ((p.t(9),), (), (), None)})
    p.pasan([9], "102", recorded=50)  # known at 10:51
    done = p.paso(10, 45)
    same("what is missing", set(p.registrada(done.e).manifiestos), {position})
    done = p.paso(11, 15)
    same("the close", [x.clase for x in done.pedidos], ["cierre"])
    # and when there is nothing to look at, the life leaves no manifest
    done = p.paso(11, 30)
    same("the manifests", p.manifiestos(done.e), {})
    repite(p)


def test_the_time_closes_a_life_without_candles(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    _, position = p.entra()
    p.card._limit = p.t(20)
    done = p.paso(19, 45)
    same("before its time", done.pedidos, ())
    done = p.paso(20)
    same("at its time", [(x.clase, x.clave) for x in done.pedidos],
         [("cierre", f"cierre:{position}:tiempo")])  # fmt: skip
    repite(p)


def test_a_life_keeps_the_version_it_entered_with_and_needs_its_card(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    s, position = p.entra()
    whole = p.servicio
    # the code that runs now gives its hash another version, or none
    p.servicio = replace(whole, version=lambda commit, digest: None)
    p.reinicia()
    p.card._invalid.add(p.t(5))
    p.pasan(range(7, 10), "102", "102", "102")
    p.prepara(p.t(10, 30))
    same("its version", p.memoria.vidas[position].leida.version, s.version)
    done = p.paso(10, 30, prepara=False)
    ((*_, request, _),) = p.registrada(done.e).efectos
    same("its version", json.loads(request)["strategy_version"], s.version.riesgo)
    p.servicio = replace(whole, fichas={})
    p.reinicia()
    with pytest.raises(PuenteError, match="its card is not installed"):
        p.prepara(p.t(10, 45))
        raise AssertionError("R12 | a life without its card")
    p.servicio = whole
    repite(p)


def test_a_life_without_its_stop_or_with_nothing_open_is_broken(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    _, position = p.entra()
    for table, where in (("position_stops", ""), ("position_states", " AND seq > 1")):
        with admin.transaction(force_rollback=True):
            admin.execute("SET LOCAL session_replication_role = replica")
            if table == "position_states":
                p.recorta(position, D(0))
            else:
                admin.execute(
                    f"DELETE FROM trading.{table} WHERE paper_account_id = %s{where}", (p.cuenta,)
                )
            with pytest.raises(VidaRota):
                modulo._abiertas(admin, p.cuenta)
                raise AssertionError(f"R12 | a life without its {table}")


# --- the instrument, occupied and given back ------------------------------------------------------


@pytest.mark.parametrize("how", ["rechaza", "deniega", "vence", "cancela", "cierra"])
def test_an_instrument_is_given_back_at_its_instant(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any], how: str
) -> None:
    """A decision at that instant finds it free, and one a microsecond before does not."""
    p = Escena(admin, servicio_riesgo)
    pares = (p.par, p.quieto())
    first = [p.senal(par) for par in pares]
    for par in pares:
        p.pasan([5, 6], "99", "101", par=par)
    done = p.paso(7, 30)
    same("the first ones", set(p.estados_de(done).values()), {"decidida"})
    # the second ones are decided in the minute 11, known at 12:03
    second = [p.senal(par, opened=5) for par in pares]
    x = p.t(12, 3)
    for n, leida in enumerate(first):
        clave = p.pedida(leida)
        at = x + n * timedelta(microseconds=1)
        if how == "cierra":
            p.cierra(p.abre(clave, p.t(7, 40)), at)
        else:
            getattr(p, how)(clave, at)
    for par in pares:
        p.pasan(range(7, 12), "99", "99", "99", "99", "101", par=par)
    p.reinicia()
    done = p.paso(12, 30)
    same("the second ones", p.estados_de(done),
         {second[0].signal_id: "decidida", second[1].signal_id: "ocupado"})  # fmt: skip
    given = {x["clave"]: datetime.fromisoformat(x["hasta"])
             for x in cuerpo(p, done.e)["liberaciones"]}  # fmt: skip
    same("the record", given, {clave_entrada(s.signal_id): x + n * timedelta(microseconds=1)
                               for n, s in enumerate(first)})  # fmt: skip
    repite(p)


def test_an_open_position_and_an_entry_in_flight_occupy(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    other = p.quieto()
    p.entra()
    flying = p.senal(other)
    p.pasan([5, 6], "99", "99", par=other)
    p.pasan([7], "101", par=other)
    done = p.paso(8, 30)
    same("the other one", p.estados_de(done), {flying.signal_id: "decidida"})
    p.reinicia()
    second = {p.senal(par, opened=5).signal_id: "ocupado" for par in (p.par, other)}
    p.pasan(range(7, 11), "101", "101", "101", "101")
    p.pasan(range(8, 11), "101", "101", "101", par=other)
    done = p.paso(11, 30)
    same("the second ones", p.estados_de(done), second)
    same("the record", cuerpo(p, done.e)["liberaciones"], [])
    repite(p)


# --- the candles that are loaded ------------------------------------------------------------------


def test_the_instruments_are_loaded_one_at_a_time_and_in_their_order(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """The lives, the signals that wait, the entries, the new signals and the others."""
    p = Escena(admin, servicio_riesgo)
    p.entra()
    waiting, flying, new, extra = (p.quieto() for _ in range(4))
    entry = p.senal(flying)
    p.pasan([5, 6, 7], "99", "99", "101", par=flying)
    same("an entry", p.estados_de(p.paso(8, 30)), {entry.signal_id: "decidida"})
    p.senal(waiting, opened=5)
    p.paso(10, 45)
    p.senal(new, opened=5, recorded=40)
    p.reinicia()
    seen: list[Par] = []
    left = [1]
    while left[-1]:
        p.memoria, n = preparar(p.service, p.servicio, p.memoria, p.t(11, 15), (extra, p.par))
        left.append(n)
        (one,) = set(p.memoria.velas) - set(seen)
        seen.append(one)
    same("the order", seen, [p.par, waiting, flying, new, extra])
    same("what is left", left[1:], [4, 3, 2, 1, 0])
    # and an instrument that nobody needs any more is let go
    p.prepara(p.t(11, 15))
    same("what is kept", set(p.memoria.velas), {p.par, waiting, flying, new})


def test_the_memory_lets_go_the_minutes_of_the_days_that_nobody_looks_at(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """Of the resolved days, today and yesterday are kept by minutes, and the ones from a signal
    that may still be decided. One that comes later has its candles read again."""
    p = Escena(admin, servicio_riesgo)
    e, corte = p.t(6, 30), CAL.corte(p.t(6, 30))
    today = floor(corte, DIA)
    start = (today - 3 * DIA - p.t0) // MIN
    plain, other = p.instrumento(), p.instrumento()
    for par in (plain, other):
        p.observa(par, Observation(p.t(start), D("0.001")), p.t(start))
        p.pasan(range(start, 5), par=par)
    old = p.senal(other, opened=-2 * 24 * 60)
    p.prepara(e, [plain])

    def by_minutes() -> dict[Par, list[int]]:
        return {
            par: [n for n in range(4) if found.con_minutos(today - n * DIA)]
            for par, found in p.memoria.velas.items()
        }

    first = floor(corte - VIGENCIA, DIA) - HISTORIA
    held = p.memoria.velas
    same("from when", {par: v.desde for par, v in held.items()}, {plain: first, other: first})
    same("up to when", {v.corte for v in held.values()}, {corte})
    asked = (today - floor(old.senal.open_time, DIA)) // DIA
    same("its minutes", by_minutes(), {plain: [0, 1], other: list(range(asked + 1))})
    late = p.senal(plain, opened=-2 * 24 * 60)
    done = p.paso(6, 30, prepara=False)
    same("what is left", done.sin_cargar, (late.signal_id,))
    same("the signal", list(p.estados_de(done)), [old.signal_id])
    p.prepara(p.t(6, 45))
    same("its minutes", by_minutes(), {plain: list(range(asked + 1))})
    done = p.paso(6, 45, prepara=False)
    same("the signal", list(p.estados_de(done)), [late.signal_id])


def test_a_new_multiplier_makes_its_candles_be_read_again(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    s = p.senal()
    p.pasan([5])
    p.paso(6, 30)
    # the same one, seen again, changes nothing
    p.observa(p.par, Observation(p.t(6, 10), D("0.001")), p.t(6, 20))
    p.paso(6, 45, prepara=False)
    p.observa(p.par, Observation(p.t(6, 40), D("0.01")), p.t(6, 50))
    p.observa(p.par, Observation(p.t(6, 41), D("0.1")), p.t(7, 40))  # never known here
    lost = p.evalua(p.t(7, 15))
    check("R12", isinstance(lost, Perdida) and lost.motivo == "sin_cargar", f"{lost}")
    p.pasan([6], "101")
    done = p.paso(7, 30)
    same("the signal", p.estados_de(done), {s.signal_id: "decidida"})
    ((seen,),) = [v["vistas"] for v in cuerpo(p, done.e)["velas"]]
    same("the multipliers", [m for _, m in seen["multiplicadores"]], ["0.001", "0.001", "0.01"])
    repite(p)


def test_only_the_last_is_read(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    """The candle of the mark of the minute 6 would fire the signal, and the one of the last not."""
    p = Escena(admin, servicio_riesgo)
    s = p.senal()
    p.pasan([5, 6])
    p.fabrica(
        ("market.data_quality_minute",
         {"market": p.par[0], "symbol": p.par[1], "channel": "mark-price", "minute_start": p.t(6),
          "flow_state": "S1", "messages": 60, "anomalies": 0, "sequence_breaks": 0,
          "reconnections": 0}),
        ("market.candles",
         {"series": "mark", "market": p.par[0], "symbol": p.par[1], "open_time": p.t(6),
          **dict.fromkeys(("open", "high", "low", "close"), D(101)), "state": "cerrada_propia",
          "evidence": "construida_flujo", "samples": 60, "flow_channel": "mark-price",
          "flow_state": "S1", "recorded_at": p.t(7, 2)}),
    )  # fmt: skip
    done = p.paso(7, 30)
    same("the signal", p.registrada(done.e).senales, {s.signal_id: "pendiente"})
    repite(p)


# --- what svc-strategy writes, and what the record says -------------------------------------------


def test_the_signals_are_read_as_svc_strategy_wrote_them(
    admin: psycopg.Connection, connect: Connect, servicio_riesgo: psycopg.Connection
) -> None:
    """Of real cards, with its own writer and its own role."""
    p = Puente(admin, servicio_riesgo)
    par, start = p.instrumento(), floor(p.now(), DIA) - 2 * DIA
    _, write = postgres(lambda: connect("kbot_strategy"))
    walk, price, minutes = random.Random(5), 100.0, []
    for n in range(36 * 60):  # it goes up, and then nowhere
        close = round(price * (1 + (0.001 if n < 600 else 0) + walk.uniform(-4e-3, 4e-3)), 2)
        high, low = max(price, close) + walk.random(), min(price, close) - walk.random()
        opened = start + n * MIN
        numbers = (D(str(round(x, 2))) for x in (price, high, low, close))
        minutes.append(
            CandleRow(opened, *numbers, D(9), D(900), "cerrada_rest", opened + MIN + 2 * S)
        )
        price = close
    rows = minutes_from_rows(*par, minutes, [Observation(start - DIA, D("0.001"))])
    sent: dict[tuple[Any, ...], SenalLeida] = {}
    for (family, digest), card in p.servicio.fichas.items():
        frames = card.frames(rows, downloaded_until=start + 2 * DIA)
        signals = card.signals(frames)[-5:]
        write([signal_row(s, frames, digest, "c" * 40, uuid.uuid4()) for s in signals])
        version = riesgo("c" * 40, digest)
        assert version is not None
        for s in signals:
            said = replace(s, levels=tuple(sorted(s.levels)))
            sent[family, s.open_time, s.direction] = SenalLeida(
                "", said, Version(family, digest, "c" * 40, version), start
            )
    has = admin.execute(
        "SELECT signal_id::text, recorded_at FROM trading.signals WHERE symbol = %s", (par[1],)
    ).fetchall()
    with modulo._lectura(servicio_riesgo):
        found, unknown = modulo._leidas(servicio_riesgo, p.servicio, [i for i, _ in has])
    same("without a version", unknown, [])
    when = dict(has)
    same("the signals", {(x.version.family, x.senal.open_time, x.senal.direction): x
                         for x in found.values()},
         {(x.version.family, x.senal.open_time, x.senal.direction):
          replace(sent[x.version.family, x.senal.open_time, x.senal.direction],
                  signal_id=i, recorded_at=when[i])
          for i, x in found.items()})  # fmt: skip
    same("how many", len(found), len(sent))
    check("R12", len(found) > 2, f"only {len(found)} signals")
    check("R12", any(None not in _etiquetas(x.senal) for x in found.values()), "no labels")


def test_the_record_says_all_that_was_read_and_decided(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, precio: dict[Any, Any]
) -> None:
    p = Escena(admin, servicio_riesgo)
    before, position = p.entra()
    other, silent = p.quieto(), p.quieto()
    s, waiting = p.senal(other, opened=5), p.senal(silent)
    unknown = p.senal(other, opened=5, commit="f" * 40)
    p.servicio = replace(
        p.servicio,
        version=lambda commit, digest: None if commit[0] == "f" else riesgo(commit, digest),
    )
    p.card._trail[p.t(5)] = 100.5
    p.card._invalid.add(p.t(5))
    p.pasan(range(7, 10), "102", "102", "102")
    p.pasan(range(5, 12), "99", None, "99", "99", "99", "98.5", "101", par=other)
    p.recorta(position, D(2))
    done = p.paso(12, 30)
    e, corte, z = done.e, CAL.corte(done.e), to_rfc3339
    has, x = cuerpo(p, e), p.t(12, 3)
    lote = datetime(2026, 12, 24, tzinfo=UTC)
    window = {"desde": z(floor(corte, DIA) - HISTORIA), "multiplicadores": [[z(p.t(-60)), "0.001"]]}

    def seen(found: dict[str, Any], hasta: datetime) -> dict[str, Any]:
        """The digest is compared by ``repite``."""
        return window | {
            "hasta": z(hasta), "huecos": [[window["desde"], z(p.t(-30))]],
            "sha256": found["sha256"],
        }  # fmt: skip

    def inst(par: Par) -> dict[str, str]:
        return {"market": par[0], "symbol": par[1]}

    (vistas,) = [v["vistas"] for v in has["velas"] if v["symbol"] == other[1]]
    velas = [
        inst(other) | {"vistas": [seen(vistas[0], p.t(12))], "faltan": [z(p.t(12))]},
        inst(silent) | {"vistas": [], "faltan": [z(p.t(5))]},
    ]
    clave = clave_entrada(s.signal_id)
    same("the record", has, {
        "formato": 1,
        "run_id": p.servicio.run_id,
        "convenciones_us": {"cadencia": 15_000_000, "margen": 15_000_000,
                            "tolerancia": 86_400_000_000, "admision": 86_400_000_000,
                            "L": 2_000_000, "V": 20_000_000},
        "e": z(e),
        "rho": z(done.rho),
        "corte": z(corte),
        "senales": sorted((s.signal_id, waiting.signal_id)),
        "sin_cargar": [unknown.signal_id],
        "velas": sorted(velas, key=lambda v: str(v["symbol"])),
        "liberaciones": [],
        "lote": {"batch_id": 7, "hasta": z(lote)},
        "referencias": [
            inst(other) | {"motivo": None, "precio": "101", "tau": z(lote - S), "t_lib": z(lote)}
        ],
        "elegibles": [inst(other) | {"x": z(x), "senales": [s.signal_id]}],
        "resultados": [
            {"signal_id": s.signal_id, "estado": "decidida", "d": z(x), "juicio": z(e),
             "disparo": z(p.t(11)), "cierre": "101.0", "stop": "100.0", "r_est": "1",
             "procedencia": [[z(p.t(5)), z(p.t(12))]]}
        ],
        "entradas": [{"clave": clave, "x": z(x), "plazo": z(CAL.plazo(x))}],
        "posiciones": [
            {"position_id": position, "cantidad": "2", "stop": "100", "causas": [
                {"tipo": "invalidacion", "vela": z(p.t(5)), "nivel": None, "procedencia": []},
                {"tipo": "arrastre", "vela": z(p.t(5)), "nivel": "100.5", "procedencia": []},
            ]}
        ],
    })  # fmt: skip
    # the manifest of the life goes apart, with its own window
    ((life, manifest),) = p.manifiestos(e).items()
    looked = [["invalidacion", z(p.t(5))], ["arrastre", z(p.t(5))]]
    same("the manifest", (life, manifest), (position, {
        "formato": 1, "faltan": [], "comprobadas": looked, "sin_precio": [],
        "vistas": seen(manifest["vistas"], p.t(10)),
    }))  # fmt: skip
    same("its signal", before.senal.symbol, p.par[1])
    repite(p)


# --- the whole chain ------------------------------------------------------------------------------


def test_a_signal_goes_on_to_its_end_with_the_gate_and_the_broker(
    admin: psycopg.Connection, servicio_riesgo: psycopg.Connection, tmp_path: Path
) -> None:
    """In the clock of the base, with the rows that each one writes and P_ref from the feed: an
    entry that the layer refuses, and another one that opens, moves its stop and closes."""
    mesa = Mesa(admin, servicio_riesgo, tmp_path)
    mesa.evaluated()
    card, one_hour = Gestora(), timedelta(hours=1)
    reloj = Calendario(cadencia=S, margen=timedelta(0), tolerancia=5 * S, admision=one_hour)
    p = Puente(admin, servicio_riesgo, (card,), reloj, mesa.paper)
    p.servicio = replace(p.servicio, version=lambda commit, digest: "v")
    par = mesa.feed.plaza.par
    p.plazas[par] = mesa.feed.plaza

    def written() -> None:
        """What ``market`` writes until now: the candles of the last hour and those of the minutes
        that closed since, with their states."""
        last = call(admin, "SELECT max(open_time) FROM market.candles WHERE symbol = %s", par[1])
        now = p.now()
        if new := (floor(now, MIN) - MIN - last) // MIN:
            mesa.feed.plaza.candles(last + new * MIN, now, count=new)
        admin.execute(
            "INSERT INTO market.minute_status (market, symbol, minute_start, status, candle_state,"
            " flow_channel, flow_state, candle_series, recorded_at) SELECT market, symbol,"
            " open_time, 'datos', state, 'trade', flow_state, series, clock_timestamp()"
            " FROM market.candles c WHERE series = 'last' AND symbol = %s AND NOT EXISTS ("
            "SELECT 1 FROM market.minute_status s WHERE s.symbol = c.symbol"
            " AND s.minute_start = c.open_time)",
            (par[1],),
        )

    written()
    t0, traded = floor(p.now(), 5 * MIN) - 40 * MIN, p.now()

    def senal(n: int) -> SenalLeida:
        """The one of a 5m candle, written now: its decision is of now. The connection has said
        something since the last trade was known."""
        after(traded + 3 * S)
        b = batch_after(admin, p.now())
        b.proofs = [proof(just_before(b))]
        mesa.feed.send(b)
        start, at = t0 + 5 * n * MIN, p.now()
        levels = (("atr", 5.0), ("disparo", 99.5))
        signal = Signal(
            card.family, *par, "5m", start, 1, at, start, levels, (None, None), (None, None),
            ((start, start + 5 * MIN),),
        )  # fmt: skip
        leida = p.leida(signal, card, at)
        return p.escribe(replace(leida, version=replace(leida.version, riesgo="v")))

    def paso(leida: SenalLeida | None = None) -> tuple[dict[str, str], list[dict[str, Any]]]:
        """The next evaluation, in its time: the states of the signals, and what it asks for."""
        e = reloj.juicio(p.now() if leida is None else leida.senal.at)
        p.prepara(e)
        after(e)
        done = p.evalua(e)
        check("R12", isinstance(done, Evaluacion), f"{e}: {done}")
        assert isinstance(done, Evaluacion)
        for pedido in done.pedidos:
            mesa.requests[pedido.clave] = {"request_sha256": pedido.sha256}
        intents = [{"intent_id": x.clave, "kind": x.clase} for x in done.pedidos]
        return {r.signal_id: r.estado for r in done.resultados}, intents

    def authorized(intent: dict[str, Any]) -> None:
        found = mesa.decide(intent)
        assert found.resultado is not None
        same(f"the gate, of {intent['kind']}", found.resultado.decision.result, "aprobada")

    first = senal(0)
    states, (entry,) = paso(first)
    same("the first one", states, {first.signal_id: "decidida"})
    mesa.cover(entry, kind="imposible")
    refused = mesa.decide(entry)
    assert refused.intencion is not None
    same("its refusal", refused.intencion["refusal"]["reason"], "cobertura_imposible")
    # its instrument is given back
    second = senal(1)
    states, (entry,) = paso(second)
    same("the second one", states, {second.signal_id: "decidida"})
    mesa.cover(entry)
    authorized(entry)
    position, quantity = mesa.opens(entry)
    mesa.back(position, 12 * MIN)
    opened = call(
        admin, "SELECT opened_at FROM trading.paper_positions WHERE position_id = %s", position
    )
    p.pares_de[position] = par
    p.nacidas[position] = Vida(position, second, floor(opened, MIN), frozenset(), None)
    # its level is of the last closed candle, and no other one closes from here to the step
    if (closes := floor(p.now(), 5 * MIN) + 5 * MIN) - p.now() < 30 * S:
        after(closes)
    written()
    card._trail[floor(p.now(), 5 * MIN) - 5 * MIN] = 97.0
    busy = senal(2)
    states, (closer,) = paso(busy)
    same("one while it is open", states, {busy.signal_id: "ocupado"})
    same("its stop", closer["kind"], "acercar_stop")
    authorized(closer)
    mesa.consume(closer)
    card._limit = p.now()
    _, (way_out,) = paso()
    same("its close", way_out["intent_id"], f"cierre:{position}:tiempo")
    authorized(way_out)
    mesa.consume(way_out)
    order, _ = mesa.order(way_out["intent_id"], "salida")
    mesa.synced()
    mesa.settle(mesa.exit(order, position, quantity, par[1], book=deep_book(mesa.feed)))
    same("the lives", modulo._abiertas(admin, mesa.paper), ())
    p.reinicia()
    last = senal(3)
    states, asked = paso(last)
    same("once it is closed", states, {last.signal_id: "decidida"})
    same("what is still to be decided", [x.clave for x in sin_decidir(admin, mesa.paper)],
         [x["intent_id"] for x in asked])  # fmt: skip


__all__ = ["CAL", "Escena", "Puente", "floor", "repite", "rule", "same"]
