"""The cycle of the risk against the base (02 §7.5.4, §7.5.6 and §7.5.9, F5-E5b): the F4 decides
over what is read, and the base records it. Rules R1, R2, R3 and R13 of §7.5.13."""

from __future__ import annotations

import dataclasses
import itertools
import json
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_UP
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import foto as fotos
from kbot.capa.auditoria import auditar
from kbot.capa.parametros import Conjunto
from kbot.capa.riesgo import (
    Auditoria,
    Decidida,
    Diferencia,
    Evaluada,
    Memoria,
    Servicio,
    SinEvaluar,
    canonico,
    decidir_intencion,
    efectivo,
    evaluar_cuenta,
    huella,
)
from kbot.core.clock import to_rfc3339
from kbot.core.decimal import accounting
from kbot.core.jcs import canonicalize
from kbot.ledger.accounts import MONEDA
from kbot.ledger.events import Event, Fee, Liberacion, MargenFutures
from kbot.risk.gate import Decision
from kbot.risk.params import RiskParameters, SideValues
from kbot.risk.snapshot import Snapshot, SnapshotError
from tests.db.test_alimento import Connect, after, batch_after, just_before, proof, second
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_asiento_db import TIERS, Desk, future_symbol
from tests.db.test_intenciones_db import LONG
from tests.db.test_ledger import book as new_book
from tests.db.test_mercado_db import Feed, millis
from tests.db.test_resultados import accepted, call, check
from tests.db.test_riesgo_db import act, one
from tests.unit.capa.contextos import contexto
from tests.unit.capa.test_captura import CONTRACT, capture
from tests.unit.capa.test_parametros import COMMIT, Carpeta, sha
from tests.unit.ledger.escenarios import Libro
from tests.unit.risk.support import LIMITS, params

pytestmark = pytest.mark.db

HORA, MINUTO = timedelta(hours=1), timedelta(minutes=1)
EIGHT = 8 * HORA


def same(rule: str, what: str, found: Any, expected: Any) -> None:
    check(rule, found == expected, f"{what}: {found!r}, and not {expected!r}")


def calibrated(symbol: str, version: str, **changes: Any) -> RiskParameters:
    """A set whose only instrument is ``symbol``, with the deadlines of a slow machine and, as
    a calibrated one, with all its decimals."""
    return params(
        **{
            "version": version,
            "k_atr": D("0.480000000000000001"),
            "b_d": {symbol: SideValues(long=D("0.001"), short=D("0.001"))},
            "g_1m": {symbol: D("0.002")},
            "t_max_seconds": {"tendencia": {"v": 86_400}},
            "tau_fresh_seconds": 3_600,
            "tau_max_seconds": 86_400,
            "tau_indet_seconds": 172_800,
            "tau_exec_seconds": 3_600,
            "w_rho_seconds": 86_400,
        }
        | changes
    )


def deep_book(feed: Feed, bid: str = "99.9", ask: str = "100") -> tuple[datetime, int]:
    """A book of 50 deep levels, with a trade and a mark at its ask: when it was received, and
    its sequence."""
    b = batch_after(feed.conn, feed.now())
    t = just_before(b)
    feed.sequence += 1
    bids, asks = (
        [[str(D(best) + sign * n * D("0.1")), "100000"] for n in range(50)]
        for best, sign in ((bid, -1), (ask, 1))
    )
    said = (feed.sequence, t, Jsonb(bids), Jsonb(asks), None)
    b.books = [(second(t), t, "FUTURES", feed.symbol, 50, True, *said)]
    b.proofs = [proof(t)]
    nanos = str(millis(t) * 1_000_000)
    b.trades = [(t, "FUTURES", feed.symbol, nanos, str(feed.sequence), ask, "1", "buy")]
    b.marks = [(t, feed.symbol, str(millis(t)), ask)]
    feed.send(b)
    return t, feed.sequence


def market(feed: Feed) -> None:
    """The whole market of the contract at 100: its rules, a deep book, its last trade and mark,
    the candles of an hour and two days of funding."""
    plaza, conn, now = feed.plaza, feed.conn, feed.now()
    conn.execute("SELECT market.prepare_partitions()")
    largest = {"maxBaseOrderSize": "1000000", "maxMarketOrderSize": 1_000_000}
    plaza.metadata(now, now, raw=Jsonb(largest))
    plaza.tiers(now, now, "0.004", "0.005", "0.006")
    plaza.fees(now, now, "0.0006")
    plaza.candles(now.replace(second=0, microsecond=0) - MINUTO, now, count=60)
    # its next funding is six hours away or more, and the last one an hour ago, whatever the hour of
    # the run: a position that a test opens, or puts some minutes back, never meets one
    following = now.replace(minute=0, second=0, microsecond=0) + EIGHT - HORA
    past = [following - n * EIGHT for n in range(6, 0, -1)]
    plaza.announced(past[0] - HORA, now, past[0], "0.0001")
    for at in past:
        plaza.settled(at, now, "0.0001")
    plaza.announced(now, now, following, "0.0001")
    deep_book(feed)


class Mesa(Desk):
    """An account whose risk is the real cycle, with its configuration and its process, over the
    connection of svc-risk; the broker is the one of ``Desk``."""

    def __init__(self, admin: psycopg.Connection, service: psycopg.Connection, root: Path) -> None:
        self.conn, self.service, self.root = admin, service, root
        self.libro = Libro(f"ciclo-{uuid.uuid4().hex}")
        self.paper = new_book(admin, self.libro, 1)
        self.requests: dict[str, dict[str, Any]] = {}
        self.ttl, self.latency = LONG, 20_000
        self.sequence = itertools.count(100)
        self.results: dict[str | None, str] = {}
        self.feed = Feed(admin, l50=True)
        self.symbol = self.feed.symbol
        market(self.feed)
        self.approved = root / "aprobados.json"
        self.approvals: list[dict[str, Any]] = []
        self.version = f"v-{uuid.uuid4().hex[:8]}"
        self.set = self.propose(self.version)
        self.memoria = Memoria.nueva(self.paper)
        self.run = str(uuid.uuid4())
        self.supervised()

    def propose(self, version: str, approved: bool = True, **changes: Any) -> Conjunto:
        """A set of this instrument in the configuration; the approvals keep the earlier ones."""
        folder = self.root / version
        folder.mkdir()
        files = Carpeta(folder)
        files.params = calibrated(self.symbol, version, **changes)
        files.files = capture(contracts=[CONTRACT | {"symbol": self.symbol}])
        for name, body in files.files.items():
            (files.capture / name).write_bytes(body)
        files.set.write_bytes(canonicalize(files.params.model_dump()))
        files.write_record()
        self.approvals.append(
            {
                "version": version,
                "huella": files.params.fingerprint(),
                "huella_registro": sha(files.record.read_bytes()),
                "dictamen": COMMIT,
            }
        )
        self.approve(self.approvals)
        return files.propose()

    def approve(self, entries: list[dict[str, Any]]) -> None:
        self.approved.write_text(json.dumps({"aprobados": entries}), encoding="utf-8")

    def servicio(self, **changes: Any) -> Servicio:
        found = Servicio(
            cuenta=self.paper,
            run_id=self.run,
            limites=LIMITS,
            aprobados=self.approved,
            propuesta=self.set,
            propuesta_invalida=None,
            auditoria=auditar(self.service, self.paper, LIMITS),
            arranque=True,
            latido_watchdog=self.now(),
        )
        return dataclasses.replace(found, **changes)

    def evaluate(self, rule: str = "R1", ronda: bool = True, **changes: Any) -> Any:
        """After a round of the broker, as with it alive, unless ``ronda`` says otherwise."""
        if ronda:
            self.supervised()
        result, self.memoria = accepted(
            rule,
            "an evaluation",
            lambda: evaluar_cuenta(self.service, self.servicio(**changes), self.memoria),
        )
        return result

    def evaluated(self, rule: str = "R1", **changes: Any) -> Evaluada:
        found = self.evaluate(rule, **changes)
        check(rule, isinstance(found, Evaluada), f"nothing was evaluated: {found}")
        assert isinstance(found, Evaluada)
        return found

    def decide(self, intent: dict[str, Any], rule: str = "R15", **changes: Any) -> Decidida:
        key = intent["intent_id"]
        given = (intent["kind"], key, self.requests[key]["request_sha256"])
        result, self.memoria = accepted(
            rule,
            "a decision",
            lambda: decidir_intencion(self.service, self.servicio(**changes), self.memoria, *given),
        )
        assert isinstance(result, Decidida)
        return result

    def signal(self, window: float = LONG, **changes: Any) -> dict[str, Any]:
        """An entry of the family of the set, registered."""
        given = {
            "family": "tendencia",
            "strategy_version": "v",
            "created_at": to_rfc3339(self.now()),
        }
        entry = self.entry(self.symbol, **(given | changes))
        accepted("R15", "an entry", lambda: self.register(entry, window))
        return entry

    def synced(self) -> Any:
        """The library of the broker, with the book of the layer: both are the one of the base."""
        self.libro.book = self.memoria.seguidor.al_dia(self.conn).libro
        return self.libro.book

    def opens(self, entry: dict[str, Any]) -> tuple[str, int]:
        """The broker consumes an authorized entry and books its lot, whole and at 100."""
        return self.fills(entry, self.consume(entry))

    def fills(self, entry: dict[str, Any], view: dict[str, Any]) -> tuple[str, int]:
        held = view["reservation"]
        position, quantity = held["position_id"], int(D(held["quantity"]))
        self.results[position] = one(
            self.conn,
            "SELECT result_id::text FROM trading.sim_results WHERE paper_account_id = %s"
            " AND position_id = %s",
            self.paper,
            position,
        )[0]
        order, acts = self.order(entry["intent_id"], "entrada")
        book, p = deep_book(self.feed), D(100)
        self.synced()
        notional = quantity * D("0.001") * p
        paid = notional * D("0.0006")
        left = D(held["cash_reserved"]) - notional - paid

        def events(known: datetime, key: str) -> list[Event]:
            fee = Fee(paid, MONEDA, D("0.0006"), "prueba", known)
            return [
                MargenFutures(known, f"{key}:1", held["reservation_id"], position, self.symbol, 1,
                              D("0.001"), quantity, p, notional, False, fee),
                Liberacion(known, f"{key}:2", held["reservation_id"], position, left, True),
            ]  # fmt: skip

        built = self.lot(
            order, "entrada", "propia", max(acts, book[0]), events, position, book=book,
            start=self.target(position, "110"), risk_tiers=TIERS,
        )  # fmt: skip
        self.settle(built)
        return position, quantity

    def asks(self, intent: dict[str, Any]) -> dict[str, Any]:
        """A management intent with its canonical instant, registered."""
        given = intent | {"created_at": to_rfc3339(self.now())}
        accepted("R15", given["kind"], lambda: self.register(given))
        return given

    def restart(self) -> None:
        """Another process: it keeps nothing of the one before."""
        self.memoria, self.run = Memoria.nueva(self.paper), str(uuid.uuid4())

    def count(self) -> int:
        return int(
            call(
                self.conn,
                "SELECT count(*) FROM trading.risk_evaluations WHERE paper_account_id = %s",
                self.paper,
            )
        )

    def in_force(self) -> bytes:
        """The body of the last set of the account."""
        text: str = call(
            self.conn,
            "SELECT body FROM trading.parameter_sets WHERE paper_account_id = %s"
            " ORDER BY seq DESC LIMIT 1",
            self.paper,
        )
        return text.encode()

    def halts(self) -> list[str]:
        rows = self.conn.execute(
            "SELECT DISTINCT ON (kind) kind, raised FROM ops.halt_flags WHERE paper_account_id = %s"
            " ORDER BY kind, seq DESC",
            (self.paper,),
        ).fetchall()
        return [kind for kind, raised in rows if raised]

    def stored(self) -> tuple[Any, ...]:
        """The last evaluation of the account and the state it left."""
        row = self.conn.execute(
            "SELECT e.evaluation_id::text, e.kind, e.record, e.record_sha256, e.snapshot_sha256,"
            " s.state, s.state_sha256, s.origin"
            " FROM trading.risk_evaluations e"
            " JOIN trading.risk_states s ON s.paper_account_id = e.paper_account_id"
            " WHERE e.paper_account_id = %s ORDER BY e.seq DESC, s.seq DESC LIMIT 1",
            (self.paper,),
        ).fetchone()
        assert row is not None
        return row

    def alerts(self) -> list[Any]:
        """The payloads of the alerts of the layer, in their order."""
        rows = self.conn.execute(
            "SELECT payload FROM ops.events WHERE paper_account_id = %s"
            " AND dedupe_key LIKE 'efecto:%%:alerta:capa:motivos:%%' ORDER BY seq",
            (self.paper,),
        ).fetchall()
        return [json.loads(row[0]) for row in rows]


def broken(*args: Any, **kwargs: Any) -> Any:
    raise SnapshotError("una vida rota")


def resolved(found: Decidida, rule: str = "R15") -> Decision:
    """The decision of the F4, which has to have been asked."""
    check(rule, found.resultado is not None, f"the F4 was not asked: {found}")
    assert found.resultado is not None
    return found.resultado.decision


def refusal(found: Decidida) -> Any:
    """Why the layer refused an intent, if it did."""
    assert found.intencion is not None
    given = found.intencion["refusal"]
    return None if given is None else given["reason"]


def only(rule: str, what: str, found: list[Any]) -> Any:
    check(rule, len(found) == 1, f"{what}: {len(found)}, and not 1")
    return found[0]


def lives(found: Evaluada) -> tuple[Any, Any]:
    """The positions and the reservations of the snapshot of an evaluation."""
    assert isinstance(found.foto, Snapshot)
    return found.foto.futures_positions, found.foto.reservations


@pytest.fixture
def mesa(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Any:
    with connect("kbot_risk") as service:
        yield Mesa(admin, service, tmp_path)


def test_a_life_from_a_new_account(mesa: Mesa) -> None:
    first = mesa.evaluated("R13")
    same("R13", "the set it adopts", first.adoptado, mesa.version)
    evaluation_id, kind, record, record_sha256, snapshot_sha256, state, state_sha256, origin = (
        mesa.stored()
    )
    same("R1", "what is stored", (evaluation_id, kind, origin),
         (first.evaluation_id, "evaluar", "cuenta_nueva"))  # fmt: skip
    same(
        "R1", "its state", (state, state_sha256), (canonico(first.evaluacion.state), huella(state))
    )
    same("R1", "its record", (json.loads(record)["evaluacion"], record_sha256),
         (json.loads(canonico(first.evaluacion)), huella(record)))  # fmt: skip
    same("R1", "its snapshot", snapshot_sha256, huella(canonico(first.foto)))

    entry = mesa.signal()
    before = mesa.count()
    same("R15", "without its coverage", mesa.decide(entry).espera, "sin_respuesta")
    same("R15", "what is recorded while it waits", mesa.count(), before)
    mesa.cover(entry)
    decided = mesa.decide(entry)
    assert decided.resultado is not None and decided.intencion is not None
    decision, held = decided.resultado.decision, decided.intencion["reservation"]
    same("R15", "the decision", (decision.result, decided.intencion["state"]),
         ("aprobada", "decidida"))  # fmt: skip
    stored = one(mesa.conn, "SELECT record, record_sha256 FROM trading.risk_decisions"
                 " WHERE intent_id = %s", entry["intent_id"])  # fmt: skip
    same("R15", "its record", stored, (canonico(decision), huella(canonico(decision))))
    assert decision.sizing_b2 is not None
    sized = decision.sizing_b2
    same("R15", "its cash", D(held["cash_reserved"]), efectivo(sized))
    assert sized.exposure and sized.entry_price and sized.fee and sized.entry_slippage
    with accounting():
        exact = sized.exposure * sized.entry_price * (1 + sized.fee + sized.entry_slippage.value)
        check("R15", 0 < D(held["cash_reserved"]) - exact < D("1e-18"), "its cash, not rounded up")
    before = mesa.count()
    again = mesa.decide(entry, "R2")
    same("R2", "a second pass", (again.resultado, again.intencion), (None, decided.intencion))
    same("R2", "what a second pass records", mesa.count(), before)

    waiting = mesa.evaluated()
    same("R13", "the reservation", [(r.reservation_id, r.cash_reserved) for r in lives(waiting)[1]],
         [(held["reservation_id"], D(held["cash_reserved"]))])  # fmt: skip
    position, quantity = mesa.opens(entry)
    same("R15", "its quantity", D(quantity), decision.quantity)
    opened, reserved = lives(mesa.evaluated())
    same("R13", "the position", [(p.position_id, p.contracts) for p in opened],
         [(position, quantity)])  # fmt: skip
    same("R13", "its reservation, ended", reserved, ())

    tighter = mesa.asks(mesa.tighten(position, "97"))
    moved = mesa.decide(tighter)
    assert moved.resultado is not None
    same("R15", "a stop move", moved.resultado.decision.result, "aprobada")
    mesa.consume(tighter)
    same("R13", "its new stop", [p.stop for p in lives(mesa.evaluated())[0]], [D(97)])

    way_out = mesa.asks(mesa.close(position, str(quantity)))
    closed = mesa.decide(way_out)
    assert closed.resultado is not None and closed.intencion is not None
    same("R15", "the exit", closed.resultado.decision.result, "aprobada")
    same("R15", "what it closes", closed.intencion["close_reservation"]["pending"], str(quantity))
    mesa.consume(way_out)
    order, _ = mesa.order(way_out["intent_id"], "salida")
    mesa.synced()
    mesa.settle(mesa.exit(order, position, quantity, mesa.symbol, book=deep_book(mesa.feed)))
    last = mesa.evaluated()
    same("R13", "the account, flat again", lives(last), ((), ()))
    # one more on each unit bought at 100, less the fee of the entry
    won = quantity * D("0.001") * (1 - 100 * D("0.0006"))
    assert isinstance(last.foto, Snapshot)
    same("R13", "its cash", last.foto.account.cash_free, 10_000 + won)
    assert last.evaluacion.measures is not None
    same("R1", "the result of the day", last.evaluacion.measures.pnl, won)

    # a process that starts again replays the whole ledger and goes on from the same state
    kept = mesa.memoria.seguidor
    mesa.restart()
    after_it = mesa.evaluated()
    same("R1", "the state after a restart",
         mesa.memoria.seguidor, kept)  # fmt: skip
    loose = {"run_id", "version"}
    same("R1", "what the F4 keeps", after_it.evaluacion.state.model_dump(exclude=loose),
         last.evaluacion.state.model_dump(exclude=loose))  # fmt: skip


def test_the_decision_does_not_depend_on_the_context_of_the_caller(mesa: Mesa) -> None:
    """A close with 1.111 contracts of another pending, decided with 3 digits: what is left."""
    mesa.evaluated("R13")
    entry = mesa.signal()
    mesa.cover(entry)
    mesa.decide(entry)
    position, quantity = mesa.opens(entry)
    check("R15", quantity > 1111, f"too small for this test: {quantity}")
    part = mesa.asks(mesa.close(position, "1111"))
    same("R15", "the first close", mesa.decide(part).resultado is not None, True)
    mesa.consume(part)
    rest = mesa.asks(mesa.close(position, str(quantity), "invalidacion"))
    with contexto(3, ROUND_UP, False):
        found = mesa.decide(rest)
    decision = resolved(found)
    same("R15", "the decision", (decision.result, decision.quantity),
         ("aprobada", D(quantity - 1111)))  # fmt: skip
    assert found.intencion is not None
    held = found.intencion["close_reservation"]
    same("R15", "what is authorized", held["pending"], str(quantity - 1111))
    with contexto(3, ROUND_UP, True):
        ((life,), reserved) = lives(mesa.evaluated())
    same("R13", "what is reserved", (life.contracts, life.close_reserved), (quantity, quantity))
    same("R13", "the closes", len(reserved), 2)


def test_the_layer_refuses_before_the_f4(mesa: Mesa) -> None:
    mesa.evaluated()
    late = mesa.signal(window=0.05)
    after(mesa.now() + timedelta(seconds=0.05))
    never = mesa.signal()
    mesa.cover(never, kind="imposible")
    before = mesa.count()
    for intent, reason in ((late, "sin_cobertura"), (never, "cobertura_imposible")):
        found = mesa.decide(intent)
        assert found.intencion is not None
        same("R15", reason, (found.intencion["state"], refusal(found)), ("rechazada_capa", reason))
        same("R2", f"{reason}, again", mesa.decide(intent, "R2").intencion, found.intencion)
    covered = mesa.signal(window=1)
    mesa.cover(covered)
    after(mesa.now() + timedelta(seconds=1))
    same("R15", "too late", refusal(mesa.decide(covered)), "admision_vencida")
    same("R15", "what the F4 was asked", mesa.count(), before)
    unknown = mesa.entry(mesa.symbol) | {"intent_id": f"entrada:{uuid.uuid4()}"}
    mesa.requests[unknown["intent_id"]] = {"request_sha256": "0" * 64}
    same("R15", "one nobody registered", mesa.decide(unknown), Decidida(None))


def test_a_request_that_is_not_canonical_is_rejected_for_its_form(mesa: Mesa) -> None:
    mesa.evaluated()
    entry = mesa.signal(created_at="2026-12-22T00:00:00Z")
    mesa.cover(entry)
    found = mesa.decide(entry)
    assert found.resultado is not None and found.intencion is not None
    decision = found.resultado.decision
    invalid = decision.reason.startswith("intencion_invalida")
    check("R15", decision.result == "rechazada" and invalid,
          f"a request with other bytes: {decision.reason}")  # fmt: skip
    same("R15", "its reservation", found.intencion["reservation"], None)


def test_a_snapshot_without_form(mesa: Mesa, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = fotos.leer
    monkeypatch.setattr(fotos, "leer", broken)
    found = mesa.evaluate()
    same(
        "R13",
        "a new account waits",
        found,
        SinEvaluar("sin_conjunto", "foto_invalida: una vida rota"),
    )
    same("R1", "and stays new", (mesa.count(), call(
        mesa.conn, "SELECT trading.account_is_new(%s)", mesa.paper)), (0, True))  # fmt: skip
    monkeypatch.setattr(fotos, "leer", whole)
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    mesa.decide(entry)
    position, quantity = mesa.opens(entry)
    way_out = mesa.asks(mesa.close(position, str(quantity)))
    tighter = mesa.asks(mesa.tighten(position, "97"))

    monkeypatch.setattr(fotos, "leer", broken)
    blind = mesa.evaluated()
    check("R1", "foto_invalida" in blind.evaluacion.account_blocks,
          f"what blocks the account: {blind.evaluacion.account_blocks}")  # fmt: skip
    before = mesa.count()
    for intent in (way_out, tighter):
        waits = mesa.decide(intent)
        same(
            "R15",
            f"{intent['kind']} waits",
            (waits.espera, waits.resultado),
            ("foto_invalida", None),
        )
    same("R15", "what is recorded of them", mesa.count(), before)
    monkeypatch.setattr(fotos, "leer", whole)
    for intent in (tighter, way_out):
        decided = mesa.decide(intent)
        assert decided.resultado is not None
        same("R15", f"{intent['kind']} later", decided.resultado.decision.result, "aprobada")


def test_an_entry_over_a_snapshot_without_form(mesa: Mesa, monkeypatch: pytest.MonkeyPatch) -> None:
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)

    monkeypatch.setattr(fotos, "leer", broken)
    found = mesa.decide(entry)
    decision = resolved(found)
    assert found.intencion is not None
    same("R15", "the entry", (decision.result, found.intencion["state"]), ("rechazada", "decidida"))
    check("R15", "foto_invalida" in (*decision.blocks, decision.reason), f"why: {decision}")


def test_a_set_that_does_not_cover_a_life_waits(mesa: Mesa) -> None:
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    mesa.decide(entry)
    position, quantity = mesa.opens(entry)
    first, other = mesa.set, future_symbol()
    mesa.set = mesa.propose("sin-ella", b_d={}, g_1m={other: D("0.002")})
    found = mesa.evaluated()
    same("R13", "the set in force", (found.adoptado, mesa.in_force()), (None, first.cuerpo))
    check("R13", len(found.sin_cubrir) > 0, "nothing says what is not covered")
    said = only("R13", "the alerts", mesa.alerts())
    same("R13", "its alert", (said["gravedad"], said["motivos"]["propuesta"]), (
        "aviso", {"version": "sin-ella", "sin_cubrir": list(found.sin_cubrir)}
    ))  # fmt: skip
    mesa.evaluated()
    same("R13", "the alerts of the same reasons", len(mesa.alerts()), 1)

    way_out = mesa.asks(mesa.close(position, str(quantity)))
    same("R13", "a decision looks at no proposal", mesa.decide(way_out, "R13").espera, None)
    same("R13", "nor does it change the alerts", len(mesa.alerts()), 1)
    mesa.consume(way_out)
    order, _ = mesa.order(way_out["intent_id"], "salida")
    mesa.synced()
    mesa.settle(mesa.exit(order, position, quantity, mesa.symbol, book=deep_book(mesa.feed)))
    before = mesa.memoria
    found = mesa.evaluated("R13")
    same(
        "R13", "without the life", (found.adoptado, mesa.in_force()), ("sin-ella", mesa.set.cuerpo)
    )
    same(
        "R13", "the reasons go away", [a["motivos"]["propuesta"] for a in mesa.alerts()][1:], [None]
    )
    # a process that still has the one before takes the one of the base, and so does a new one
    mesa.memoria = before
    same("R13", "over another process", mesa.evaluated("R13").adoptado, None)
    mesa.restart()
    same("R13", "after a restart", mesa.evaluated("R13").adoptado, None)


def test_a_set_that_cannot_be_recovered(mesa: Mesa) -> None:
    same("R13", "without any set", mesa.evaluate(propuesta=None),
         SinEvaluar("sin_conjunto", "no se propone ninguno"))  # fmt: skip
    same("R13", "with an invalid one", mesa.evaluate(propuesta=None, propuesta_invalida="rota"),
         SinEvaluar("sin_conjunto", "rota"))  # fmt: skip
    mesa.evaluated("R13")
    mesa.evaluated("R13")  # which reads the set back from the base
    entry = mesa.signal()
    mesa.cover(entry)
    mesa.approve([])
    same("R13", "the process that has it goes on", mesa.evaluated("R13").adoptado, None)
    mesa.restart()
    before = mesa.count()
    for _ in range(2):
        found = mesa.evaluate("R13")
        check("R13", isinstance(found, SinEvaluar), f"a new process evaluates: {found}")
        same("R13", "a new process", found.motivo, "conjunto_irrecuperable")
        same("R13", "a decision", mesa.decide(entry, "R13").espera, "conjunto_irrecuperable")
        same("R13", "its halt", mesa.halts(), ["parametros"])
    same("R13", "what is recorded", mesa.count(), before)
    raised = call(mesa.conn, "SELECT count(*) FROM ops.events WHERE paper_account_id = %s"
                  " AND dedupe_key LIKE 'parada:%%'", mesa.paper)  # fmt: skip
    same("R13", "its alert", raised, 1)
    mesa.approve(mesa.approvals)
    decided = resolved(mesa.decide(entry, "R13"), "R13")
    same("R13", "once it is back", (decided.result, mesa.halts()), ("aprobada", []))


def test_an_action_of_the_owner(mesa: Mesa) -> None:
    mesa.evaluated()
    audit = f"a-{uuid.uuid4().hex}"
    act(mesa.conn, mesa.paper, audit_id=audit, kind="reiniciar_pico")
    found = mesa.evaluated()
    same("R1", "its action", [(a.audit_id, a.kind) for a in found.evaluacion.actions],
         [(audit, "reiniciar_pico")])  # fmt: skip
    stored = one(mesa.conn, "SELECT applied, reason FROM trading.owner_action_results"
                 " WHERE audit_id = %s", audit)  # fmt: skip
    (action,) = found.evaluacion.actions
    same("R1", "its result", stored, (action.applied, action.reason))
    same("R1", "only once", mesa.evaluated().evaluacion.actions, ())


def test_a_saved_state_that_is_not_whole(mesa: Mesa) -> None:
    """A text that is not the one of its hash is a lost state (§6.10.2)."""
    mesa.evaluated()
    with mesa.conn.transaction():
        mesa.conn.execute("SET LOCAL session_replication_role = replica")
        mesa.conn.execute(
            "UPDATE trading.risk_states SET state = replace(state, '\"10000\"', '\"10001\"')"
            " WHERE paper_account_id = %s",
            (mesa.paper,),
        )
    found = mesa.evaluated()
    check("R1", found.evaluacion.state.unreliable, "a state with other bytes is trusted")
    same("R1", "its origin", mesa.stored()[-1], "estado_perdido")


def test_each_evaluation_is_audited_once(mesa: Mesa) -> None:
    """Every evaluation that keeps its snapshot, by the one after it, also of another process."""
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    mesa.decide(entry)
    mesa.restart()
    mesa.evaluated()
    mesa.opens(entry)
    act(mesa.conn, mesa.paper, audit_id=f"a-{uuid.uuid4().hex}", kind="reiniciar_pico")
    mesa.evaluated()
    records = [json.loads(row[0])["capa"]["auditoria"] for row in mesa.conn.execute(
        "SELECT record FROM trading.risk_evaluations WHERE paper_account_id = %s ORDER BY seq",
        (mesa.paper,)).fetchall()]  # fmt: skip
    last = auditar(mesa.service, mesa.paper, LIMITS)
    seqs = [row[0] for row in mesa.conn.execute(
        "SELECT seq FROM trading.risk_evaluations WHERE paper_account_id = %s ORDER BY seq",
        (mesa.paper,)).fetchall()]  # fmt: skip
    kept = call(mesa.conn, "SELECT count(*) FROM trading.risk_evaluations"
                " WHERE paper_account_id = %s AND snapshot IS NOT NULL", mesa.paper)  # fmt: skip
    same("R14", "how far each one got", [r["hasta"] for r in records], [0, *seqs[:-1]])
    same("R14", "how far the last one gets", (last.hasta, last.completa), (seqs[-1], True))
    same("R14", "all of them", last.revisadas + sum(r["revisadas"] for r in records), kept)
    same("R14", "what differs", ([r["diferencias"] for r in records], last.diferencias),
         ([[]] * len(records), ()))  # fmt: skip
    # by parts, it gets as far
    with mesa.conn.transaction():
        mesa.conn.execute("SET LOCAL session_replication_role = replica")
        mesa.conn.execute(
            "UPDATE trading.risk_evaluations SET record ="
            " jsonb_set(record::jsonb, '{capa,auditoria,hasta}', '0')::text"
            " WHERE paper_account_id = %s AND seq = %s",
            (mesa.paper, seqs[-1]),
        )
        first = auditar(mesa.conn, mesa.paper, LIMITS, tope=2)
        whole = auditar(mesa.conn, mesa.paper, LIMITS)
    same("R14", "a part", (first.hasta, first.completa, first.revisadas), (seqs[1], False, 2))
    same("R14", "the record that was changed", whole.diferencias,
         (Diferencia(mesa.stored()[0], ("registro: no es el de su huella",)),))  # fmt: skip


def test_a_decision_tells_what_the_audit_found(mesa: Mesa) -> None:
    """The first evaluation that carries it is the one of an entry, and nobody audits it again."""
    first = mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    text = '"redondeos":[]'
    rewrite(mesa, "risk_evaluations", "record", first.evaluation_id, text, text + " ")
    found = resolved(mesa.decide(entry, "R14"), "R14")
    same("R14", "the entry", found.blocks, ("parada_general",))
    said = only("R14", "the alerts", mesa.alerts())
    same("R14", "its alert", (said["gravedad"], said["motivos"]["auditoria"]),
         ("critica", [f"{first.evaluation_id}: registro"]))  # fmt: skip
    mesa.evaluated()
    same("R14", "the alerts after it", len(mesa.alerts()), 1)


def rewrite(mesa: Mesa, table: str, field: str, evaluation: str, old: str, new: str) -> None:
    """A stored text with another content and the hash of it: what a wrong process would leave."""
    with mesa.conn.transaction():
        mesa.conn.execute("SET LOCAL session_replication_role = replica")
        done = mesa.conn.execute(
            f"UPDATE trading.{table} SET {field} = replace({field}, %(old)s, %(new)s),"
            f" {field}_sha256 = encode(sha256(convert_to("
            f"replace({field}, %(old)s, %(new)s), 'UTF8')), 'hex')"
            f" WHERE evaluation_id = %(id)s AND position(%(old)s in {field}) > 0",
            {"old": old, "new": new, "id": evaluation},
        )
        assert done.rowcount == 1


def test_a_decision_that_the_f4_does_not_take(mesa: Mesa, monkeypatch: pytest.MonkeyPatch) -> None:
    """§7.5.1: an incident, with the account in its general stop until the owner lifts it."""
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    decided = mesa.decide(entry)
    assert decided.resultado is not None
    wrong = mesa.stored()[0]
    rewrite(mesa, "risk_decisions", "record", wrong, '"aprobada"', '"reducida"')
    mesa.restart()
    with monkeypatch.context() as patch:
        # a snapshot without form tells the F4 nothing: the evaluations after it find it again
        patch.setattr(fotos, "leer", broken)
        for _ in range(2):
            blocks = mesa.evaluated().evaluacion.account_blocks
            same("R14", "without form", blocks, ("foto_invalida",))
    found = mesa.evaluated()
    check("R14", "parada_general" in found.evaluacion.account_blocks,
          f"what blocks the account: {found.evaluacion.account_blocks}")  # fmt: skip
    # one alert without form, and another one with the invariant that is broken
    said = [(a["gravedad"], a["motivos"]["auditoria"], a["motivos"]["rotos"])
            for a in mesa.alerts()]  # fmt: skip
    difference = [f"{wrong}: decision"]
    same("R14", "its alerts", said,
         [("critica", difference, []), ("critica", difference, ["auditoria"])])  # fmt: skip
    # the stop stays, although the audit has nothing more to say
    again = mesa.evaluated()
    same("R14", "the next audit", mesa.servicio().auditoria.diferencias, ())
    check("R14", "parada_general" in again.evaluacion.account_blocks, "the stop went away")
    act(mesa.conn, mesa.paper, audit_id=f"a-{uuid.uuid4().hex}", kind="reanudar_parada")
    lifted = mesa.evaluated().evaluacion
    same("R14", "the action of the owner", [a.applied for a in lifted.actions], [True])
    mesa.restart()
    same("R14", "the account", mesa.evaluated().evaluacion.account_blocks, ())


def test_a_decision_replays_what_is_new_in_the_ledger(mesa: Mesa) -> None:
    """What was booked after the last evaluation of the process counts in the decision too."""
    mesa.evaluated()
    entry, other = mesa.signal(), mesa.signal()
    mesa.cover(entry)
    mesa.cover(other)
    same("R13", "an entry", resolved(mesa.decide(entry)).result, "aprobada")  # it books its cash
    line = one(
        mesa.conn,
        "SELECT p.event_id, p.ordinal, p.line FROM ledger.postings p JOIN ledger.journal j"
        " USING (event_id, ordinal) WHERE p.paper_account_id = %s ORDER BY j.entry_seq DESC,"
        " p.line LIMIT 1",
        mesa.paper,
    )

    def shift(much: int) -> None:
        with mesa.conn.transaction():
            mesa.conn.execute("SET LOCAL session_replication_role = replica")
            mesa.conn.execute(
                "UPDATE ledger.postings SET amount = amount + %s"
                " WHERE event_id = %s AND ordinal = %s AND line = %s",
                (much, *line),
            )

    shift(1)
    blocks = resolved(mesa.decide(other, "R13"), "R13").blocks
    shift(-1)
    check("R13", "equity_invalida" in blocks, f"over a ledger that does not replay: {blocks}")


def test_what_other_code_decided_is_counted(mesa: Mesa) -> None:
    first = mesa.evaluated()
    rewrite(mesa, "risk_evaluations", "record", first.evaluation_id, '"f4":"', '"f4":"otra')
    found = auditar(mesa.service, mesa.paper, LIMITS)
    same("R14", "the audit", (found.revisadas, found.sin_comparar, found.diferencias), (0, 1, ()))


def test_the_limits_of_the_code_are_the_ones_of_the_base(mesa: Mesa) -> None:
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    other = LIMITS.model_copy(update={"max_risk_per_trade_pct": D("0.25")})
    found = mesa.decide(entry, limites=other)
    assert found.resultado is not None
    decision = found.resultado.decision
    same("R13", "an entry with other limits", decision.result, "rechazada")
    check("R13", "limites_alterados" in decision.blocks, f"its blocks: {decision.blocks}")


@pytest.mark.parametrize(
    ("said", "block"),
    [
        ({"arranque": False}, "no_reconciliado"),
        (
            {"auditoria": Auditoria(0, 1, True, 1, 0, (Diferencia("x", ("registro",)),))},
            "parada_general",
        ),
        ({"latido_watchdog": None}, "sin_watchdog"),
    ],
)
def test_what_the_process_has_not_proved_blocks_an_entry(
    mesa: Mesa, said: dict[str, Any], block: str
) -> None:
    mesa.evaluated()
    entry = mesa.signal()
    mesa.cover(entry)
    found = mesa.decide(entry, **said)
    assert found.resultado is not None
    decision = found.resultado.decision
    same(
        "R13", f"an entry with {said}", (decision.result, decision.blocks), ("rechazada", (block,))
    )
