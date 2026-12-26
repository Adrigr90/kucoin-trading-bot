"""What the watchdog sees, its actions and how ``svc-risk`` takes them in (02 §7.7.7; F5-E6b), in
PostgreSQL and with the role of each service.

The rules, as "PRn | what failed", are those of 02 §7.7.11: PR5 an action has its effect once and
goes before anything else, and PR6 no breach is lost."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa import actuaciones, riesgo
from kbot.capa.actuaciones import (
    Infraccion,
    Vigia,
    actuar,
    desenlace,
    integrar,
    observar,
    sin_evidencia,
)
from kbot.capa.auditoria import auditar
from kbot.capa.riesgo import Memoria
from kbot.core.clock import to_rfc3339
from kbot.ledger.reconcile import Resultado
from kbot.risk.states import RiskState
from tests.db.test_alimento import feed_partitions as feed_partitions
from tests.db.test_ciclo_db import deep_book, rewrite
from tests.db.test_intenciones_db import Connect
from tests.db.test_resultados import accepted, call, check, refused
from tests.db.test_riesgo_db import act, consumer, locked
from tests.db.test_tareas_db import Sala
from tests.unit.risk.support import LIMITS

pytestmark = pytest.mark.db

SEC = timedelta(seconds=1)


class Guardia(Sala):
    """The account with an open life, ``svc-risk`` and the watchdog, each with its session."""

    def __init__(self, admin: psycopg.Connection, connect: Connect, root: Path) -> None:
        super().__init__(admin, connect, root)
        self.memoria = Memoria.nueva(self.paper)
        self.abre()

    def abre(self) -> None:
        self.vigia.latir("sana")
        check("PR2", self.tareas.arrancar(), f"{self.starts()}")
        accepted("PR5", "the evaluation that adopts the set", self.tareas.evaluar)
        entry = self.mesa.signal()
        self.mesa.cover(entry)
        accepted("PR5", "its decision", lambda: self.tareas.decidir(self.tareas.solicitudes()[0]))
        self.mesa.opens(entry)
        self.evalua()

    def evalua(self) -> None:
        """A round of the broker and an evaluation of ``svc-risk``."""
        self.mesa.supervised()
        accepted("PR5", "an evaluation of svc-risk", self.tareas.evaluar)

    def precio(self, bid: str) -> None:
        deep_book(self.mesa.feed, bid, str(Decimal(bid) + 1))

    def observa(self) -> Infraccion | None:
        service = Vigia(self.paper, self.vigia.run_id, LIMITS, self.mesa.approved)
        found, self.memoria = accepted(
            "PR6", "a look", lambda: observar(self.vigia.conn, service, self.memoria)
        )
        check("PR6", found.motivo is None, f"nothing was evaluated: {found.motivo}")
        breach: Infraccion | None = found.infraccion
        return breach

    def toca(self, recupera: str | None = "98.5") -> Infraccion:
        """The daily limit is touched, only the watchdog sees it, and the price comes back: to a
        bit less than before, so there is no new peak."""
        self.precio("60")
        self.mesa.supervised()
        found = self.observa()
        check("PR6", found is not None, "a loss of 40 % of a life is no breach")
        assert found is not None
        check("PR6", "limite_diario" in found.paradas, f"{found.paradas}")
        if recupera is not None:
            self.precio(recupera)
        return found

    @contextmanager
    def rota(self) -> Iterator[None]:
        """An invariant of §7.5.7 that is broken meanwhile, as if by other means: the reservation
        of the life ended before it was consumed. The F4 raises its general stop."""
        move = (
            "UPDATE trading.reservation_ends e SET ended_at = ended_at + %s"
            " FROM trading.risk_reservations r JOIN trading.consumptions c USING (intent_id)"
            " WHERE r.reservation_id = e.reservation_id AND r.paper_account_id = %s"
        )
        for step in (-timedelta(days=1), timedelta(days=1)):
            with self.mesa.conn.transaction():
                self.mesa.conn.execute("SET LOCAL session_replication_role = replica")
                assert self.mesa.conn.execute(move, (step, self.paper)).rowcount == 1
            if step < timedelta(0):
                yield

    def acaba(self, found: Infraccion, desde: Any = None) -> str | None:
        return desenlace(self.vigia.conn, self.paper, found, desde or self.vigia.inicio)

    def actua(self, found: Infraccion, causa: str = "riesgo_parado") -> str:
        state: str = accepted(
            "PR5",
            "an action",
            lambda: actuar(self.vigia.conn, self.paper, found.peticion(causa), found.foto),
        )
        return state

    def pierde(self, origen: str = "a") -> str:
        """The action of what may have been lost; its identity."""
        text = sin_evidencia(self.paper, origen)
        state = accepted(
            "PR5", "without evidence", lambda: actuar(self.vigia.conn, self.paper, text, None)
        )
        check("PR6", state == "en_conflicto", f"{state}")
        return hashlib.sha256(text.encode()).hexdigest()

    def resuelve(self, action: str) -> bool:
        with locked(self.mesa.conn, self.paper, "propietario"):
            sql = "SELECT ops.resolve_watchdog(%s, %s, 'visto')"
            return bool(call(self.mesa.conn, sql, self.paper, action))

    def estados(self) -> list[list[str]]:
        """The states of each action, in order."""
        rows = self.mesa.conn.execute(
            "SELECT array_agg(s.state ORDER BY s.step) FROM ops.watchdog_actions a"
            " JOIN ops.watchdog_action_states s USING (action_id)"
            " WHERE a.paper_account_id = %s GROUP BY a.seq ORDER BY a.seq",
            (self.paper,),
        ).fetchall()
        return [row[0] for row in rows]

    def parada(self) -> bool:
        return "watchdog" in self.mesa.halts()

    def estado(self) -> RiskState:
        return RiskState.model_validate_json(self.mesa.stored()[5])


@pytest.fixture
def guardia(admin: psycopg.Connection, connect: Connect, tmp_path: Path) -> Iterator[Guardia]:
    found = Guardia(admin, connect, tmp_path)
    with found.stack:
        yield found


def conflicto(guardia: Guardia, action: str, conn: psycopg.Connection | None = None) -> None:
    risk = conn or guardia.tareas.conn
    with locked(risk, guardia.paper, "riesgo"):
        call(risk, "SELECT ops.watchdog_conflict(%s, %s, 'x')", guardia.paper, action)


def ident(found: Infraccion, causa: str = "riesgo_parado") -> str:
    return hashlib.sha256(found.peticion(causa).encode()).hexdigest()


def test_an_account_without_a_breach(guardia: Guardia) -> None:
    before = guardia.mesa.count()
    check("PR6", guardia.observa() is None, "a quiet account has a breach")
    check("PR6", guardia.mesa.count() == before, "the watchdog writes an evaluation")


def test_the_watchdog_looks_while_the_account_is_taken(guardia: Guardia) -> None:
    """§7.7.7: a ``svc-risk`` that hangs with it does not blind the watchdog."""
    guardia.precio("60")
    guardia.mesa.supervised()
    with locked(guardia.mesa.conn, guardia.paper, "riesgo"):
        check("PR6", guardia.observa() is not None, "it sees nothing")


def test_a_breach_that_svc_risk_sees_too(guardia: Guardia) -> None:
    found = guardia.toca(recupera=None)
    check("PR6", guardia.acaba(found) is None, "it ends without waiting for svc-risk")
    guardia.evalua()
    check("PR6", guardia.acaba(found) == "atendida", f"{guardia.acaba(found)}")
    check("PR6", guardia.observa() is None, "a breach that the state has is seen again")
    check("PR6", guardia.actua(found) == "superada", f"{guardia.estados()}")
    check("PR6", not guardia.parada(), "a breach that the F4 saw raises the halt")


def test_a_breach_that_only_the_watchdog_saw(guardia: Guardia) -> None:
    """The price came back and ``svc-risk`` did not evaluate: its action is taken in before the
    evaluation of now, and the limit stays."""
    found = guardia.toca()
    check("PR6", guardia.acaba(found) is None, "it ends without waiting for svc-risk")
    check("PR6", guardia.observa() is None, "the price did not come back")
    check("PR5", guardia.actua(found) == "aplicada", f"{guardia.estados()}")
    check("PR5", guardia.parada(), "an applied action raises no halt")
    check("PR5", guardia.actua(found) == "aplicada", "the same one is not the same")
    check("PR5", guardia.estados() == [["aplicada"]], f"{guardia.estados()}")
    guardia.precio("60")
    check("PR6", guardia.observa() is None, "another action for the same halt")
    guardia.precio("98.5")

    before = guardia.mesa.count()
    guardia.evalua()
    check("PR5", guardia.estados() == [["aplicada", "integrada"]], f"{guardia.estados()}")
    check("PR5", guardia.mesa.count() == before + 2, "its evaluation, and the one of now")
    check("PR5", not guardia.parada(), "the halt stays after its action ends")
    check("PR6", guardia.estado().daily_limit_until is not None, "the limit is not in the state")
    (at, later) = guardia.mesa.conn.execute(
        "SELECT e.evaluated_at, s.state = 'integrada' AND s.recorded_at > e.evaluated_at"
        " FROM ops.watchdog_action_states s"
        " JOIN trading.risk_evaluations e USING (evaluation_id) WHERE s.action_id = %s",
        (ident(found),),
    ).fetchone() or (None, None)
    check("PR6", (at, later) == (found.visto, True), f"evaluated at {at}, and taken in then")
    check("PR5", guardia.actua(found) == "integrada", "after it ended, it begins again")
    check("PR5", not guardia.parada(), "after it ended, it raises the halt again")
    run = call(
        guardia.mesa.conn,
        "SELECT state::jsonb ->> 'run_id' FROM trading.risk_states s"
        " JOIN trading.risk_evaluations e ON e.paper_account_id = s.paper_account_id"
        " AND e.state_seq = s.seq WHERE e.paper_account_id = %s AND e.evaluated_at = %s",
        guardia.paper,
        found.visto,
    )
    check("PR2", run != guardia.vigia.run_id, "the start of svc-risk, as proved by the watchdog")
    audited = auditar(guardia.mesa.conn, guardia.paper, LIMITS)
    check("PR5", audited.completa and not audited.diferencias, f"{audited}")
    alerts = guardia.mesa.conn.execute(
        "SELECT payload::jsonb ->> 'estado' FROM ops.events WHERE paper_account_id = %s"
        " AND dedupe_key LIKE 'watchdog:%%'",
        (guardia.paper,),
    ).fetchall()
    check("PR5", alerts == [("aplicada",)], f"the alerts: {alerts}")


def test_a_breach_that_svc_risk_could_see_and_did_not(guardia: Guardia) -> None:
    """It evaluated after it, with the price back: no wait. With another state, a conflict, and
    only the owner takes the halt away."""
    found = guardia.toca(recupera="150")  # a new peak: another state
    guardia.evalua()
    check("PR6", guardia.acaba(found) == "desacuerdo", f"{guardia.acaba(found)}")
    check("PR6", guardia.actua(found, "desacuerdo") == "en_conflicto", f"{guardia.estados()}")
    guardia.precio("60")
    guardia.mesa.supervised()
    check("PR6", guardia.observa() is None, "another action for the halt of a conflict")
    guardia.precio("150")
    guardia.evalua()
    check("PR6", guardia.parada(), "an evaluation takes away the halt of a conflict")
    check("PR6", guardia.estado().daily_limit_until is None, "a conflict changes the state")
    action = ident(found, "desacuerdo")
    check("PR5", accepted("PR5", "the owner", lambda: guardia.resuelve(action)), "resolved")
    check("PR5", not guardia.parada(), "the halt stays once resolved")
    again = accepted("PR5", "the owner again", lambda: guardia.resuelve(action))
    check("PR5", not again, "resolved twice")
    check("PR5", guardia.estados() == [["en_conflicto", "resuelta"]], f"{guardia.estados()}")


def test_the_same_state_after_it_is_repeated(guardia: Guardia) -> None:
    """It could have seen it and did not, but it left the state as it was: it is repeated."""
    found = guardia.toca()
    guardia.evalua()
    check("PR6", guardia.acaba(found) == "desacuerdo", f"{guardia.acaba(found)}")
    check("PR6", guardia.actua(found, "desacuerdo") == "aplicada", f"{guardia.estados()}")
    guardia.evalua()
    check("PR6", guardia.estado().daily_limit_until is not None, "the limit is not in the state")


def test_an_evaluation_that_could_not_see_it_contradicts_nothing(guardia: Guardia) -> None:
    """With the account half settled, no financial limit begins (§7.7.1)."""
    found = guardia.toca()
    call(guardia.mesa.conn, "SELECT trading.open_round(%s, 'evento')", guardia.paper)
    check("PR4", not guardia.tareas.evaluar(), "the account is not half settled")
    check("PR6", guardia.acaba(found) is None, f"{guardia.acaba(found)}")
    general = Infraccion({**found.datos, "paradas": ["parada_general"]}, found.foto)
    check("PR6", guardia.acaba(general) == "desacuerdo", f"{guardia.acaba(general)}")


def test_how_long_it_waits_for_svc_risk(guardia: Guardia, monkeypatch: pytest.MonkeyPatch) -> None:
    found = guardia.toca()
    check("PR6", guardia.acaba(found) is None, "it does not wait")
    check("PR6", guardia.acaba(found, found.visto + SEC) == "riesgo_parado", "of before the outage")
    monkeypatch.setattr(actuaciones, "ESPERA", timedelta(0))
    check("PR6", guardia.acaba(found) == "riesgo_parado", "after the wait")
    monkeypatch.undo()
    check("PR6", timedelta(seconds=20) < actuaciones.ESPERA, "less than a transaction of svc-risk")


def test_a_daily_limit_that_had_ended_is_not_the_one_of_now(guardia: Guardia) -> None:
    """The state in force may keep a limit of yesterday: another breach, today, is not seen."""
    found = guardia.toca(recupera=None)
    guardia.evalua()
    until = guardia.estado().daily_limit_until
    assert until is not None

    def unseen(at: Any) -> Any:
        sql = "SELECT ops.unseen_breaches(%s, ARRAY['limite_diario'], %s)"
        return call(guardia.vigia.conn, sql, guardia.paper, at)

    check("PR6", unseen(found.visto) == [], f"{unseen(found.visto)}")
    check("PR6", unseen(until - SEC / 1000) == [], "in force until its last instant")
    check("PR6", unseen(until) == ["limite_diario"], f"{unseen(until)}")


def test_each_halt_has_its_place_in_the_state(guardia: Guardia) -> None:
    places = {
        "limite_diario": "daily_limit_until",
        "halt_dd": "halt_dd_since",
        "parada_general": "general_stop_since",
    }
    conn = guardia.mesa.conn
    for name, field in places.items():
        with conn.transaction(force_rollback=True):
            conn.execute("SET LOCAL session_replication_role = replica")
            conn.execute(
                "UPDATE trading.risk_states SET state = (state::jsonb || jsonb_build_object("
                "%s::text, clock_timestamp() + interval '1 day'))::text"
                " WHERE paper_account_id = %s",
                (field, guardia.paper),
            )
            sql = "SELECT ops.unseen_breaches(%s, %s, clock_timestamp())"
            unseen = call(conn, sql, guardia.paper, list(places))
        check("PR6", unseen == sorted(places.keys() - {name}), f"with {name}: {unseen}")


def test_what_is_of_another_account(
    guardia: Guardia, admin: psycopg.Connection, connect: Connect, tmp_path: Path
) -> None:
    """Nothing that waits, ends or is seen in an account counts in another one."""
    (tmp_path / "otra").mkdir()
    other = Guardia(admin, connect, tmp_path / "otra")
    with other.stack:
        theirs = other.toca()
        other.actua(theirs)
        lost = other.pierde()
        now = guardia.mesa.feed.now()  # the last reading of the fees had only those of the other
        guardia.mesa.feed.plaza.fees(now, now, "0.0006")
        found = guardia.toca()
        guardia.evalua()
        refused("PR5", "resolving it", lambda: guardia.resuelve(lost), because="conflict")
        refused("PR5", "its conflict", lambda: conflicto(guardia, ident(theirs)), because="waits")
        check("PR5", guardia.actua(found, "desacuerdo") == "aplicada", f"{guardia.estados()}")
        guardia.evalua()
        check("PR5", guardia.estados() == [["aplicada", "integrada"]], f"{guardia.estados()}")
        check("PR5", not guardia.parada(), "the halt waits for the actions of the other")
        waiting = [["aplicada"], ["en_conflicto"]]
        check("PR5", other.estados() == waiting and other.parada(), f"{other.estados()}")
        with other.rota():
            other.evalua()
        check("PR6", other.estado().general_stop_since is not None, "the other did not stop")
        sql = "SELECT ops.unseen_breaches(%s, ARRAY['parada_general'], %s)"
        unseen = call(guardia.vigia.conn, sql, guardia.paper, found.visto)
        check("PR6", unseen == ["parada_general"], "seen by the evaluation of the other")


def test_the_same_action_again_is_the_same_one(
    guardia: Guardia, admin: psycopg.Connection, connect: Connect, tmp_path: Path
) -> None:
    """Once it is confirmed, whatever its state, the same request only says how it is; and it is
    not the same with another account nor with another snapshot (F5E6B-02)."""
    (tmp_path / "otra").mkdir()
    other = Guardia(admin, connect, tmp_path / "otra")
    found = guardia.toca()
    request = found.peticion("riesgo_parado")
    with other.stack:

        def same(state: str) -> None:
            before, theirs = guardia.estados(), other.estados()
            halts = guardia.parada(), other.parada()
            check("PR5", guardia.actua(found) == state, f"it is {guardia.estados()}")
            for what, who, photo, because in (
                ("of another account", other, found.foto, "of the account"),
                ("of another account, without its snapshot", other, None, "of the account"),
                ("with another snapshot", guardia, found.foto + " ", "with this snapshot"),
                ("without its snapshot", guardia, None, "with this snapshot"),
            ):

                def run(w: Guardia = who, f: str | None = photo) -> None:
                    actuar(w.vigia.conn, w.paper, request, f)

                refused("PR5", f"the same action {what}, {state}", run, because=because)
            check("PR5", (guardia.estados(), other.estados()) == (before, theirs), "it wrote")
            check("PR5", (guardia.parada(), other.parada()) == halts, "a halt has moved")

        guardia.actua(found)
        same("aplicada")
        guardia.evalua()
        same("integrada")
        lost = sin_evidencia(guardia.paper, "a")
        guardia.pierde()
        for what, who, photo, because in (
            ("of another account", other, None, "of the account"),
            ("with a snapshot", guardia, found.foto, "with this snapshot"),
        ):

            def run(w: Guardia = who, f: str | None = photo) -> None:
                actuar(w.vigia.conn, w.paper, lost, f)

            refused("PR5", f"what may have been lost, {what}", run, because=because)
        guardia.pierde()
        check("PR5", not other.estados() and not other.parada(), f"{other.estados()}")


def test_only_the_session_of_each_service(guardia: Guardia) -> None:
    found = guardia.toca()
    request = found.peticion("riesgo_parado")
    with guardia.connect("kbot_watchdog") as conn:
        refused("PR2", "an action of a process that is not the watchdog of the account",
                lambda: actuar(conn, guardia.paper, request, found.foto),
                because="sin_sesion")  # fmt: skip
    guardia.actua(found)
    with guardia.connect("kbot_risk") as conn:
        refused("PR2", "a conflict of a process that is not its svc-risk",
                lambda: conflicto(guardia, ident(found), conn), because="sin_sesion")  # fmt: skip
    check("PR2", guardia.estados() == [["aplicada"]], f"{guardia.estados()}")


def other_limits(guardia: Guardia, patch: pytest.MonkeyPatch) -> str:
    limits = LIMITS.model_copy(update={"max_daily_loss_pct": Decimal("50")})
    guardia.tareas.base = dataclasses.replace(guardia.tareas.base, limites=limits)
    return "limites_sha256"


def other_code(guardia: Guardia, patch: pytest.MonkeyPatch) -> str:
    patch.setattr(actuaciones, "identidad_f4", lambda: "0" * 64)
    return "f4_sha256"


def other_result(guardia: Guardia, patch: pytest.MonkeyPatch) -> str:
    good = actuaciones.evaluar

    def wrong(*args: Any) -> Any:
        found = good(*args)
        state = found.state.model_copy(update={"daily_limit_until": None})
        return dataclasses.replace(found, state=state)

    patch.setattr(actuaciones, "evaluar", wrong)
    return "otra huella"


def cannot(guardia: Guardia, patch: pytest.MonkeyPatch) -> str:
    def fails(*args: Any) -> Any:
        raise ValueError("x")

    patch.setattr(actuaciones, "evaluar", fails)
    return "no se puede repetir"


@pytest.mark.parametrize("why", [other_limits, other_code, other_result, cannot])
def test_an_action_that_cannot_be_repeated(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch, why: Callable[..., str]
) -> None:
    """A conflict, and ``svc-risk`` goes on evaluating with the halt raised."""
    found = guardia.toca()
    guardia.actua(found)
    said = why(guardia, monkeypatch)
    guardia.evalua()
    monkeypatch.undo()
    check("PR6", guardia.estados() == [["aplicada", "en_conflicto"]], f"{guardia.estados()}")
    check("PR6", guardia.parada(), "the halt of a conflict is not there")
    check("PR6", guardia.estado().daily_limit_until is None, "it was taken in with other inputs")
    (cause, alert) = guardia.mesa.conn.execute(
        "SELECT s.cause, e.payload::jsonb ->> 'motivo' FROM ops.watchdog_action_states s"
        " JOIN ops.events e ON e.dedupe_key = 'watchdog:' || s.action_id || ':conflicto'"
        " WHERE s.action_id = %s AND s.state = 'en_conflicto'",
        (ident(found),),
    ).fetchone() or ("", "")
    check("PR6", said in cause and cause == alert, f"{cause} | {alert}")
    check("PR5", guardia.actua(found) == "en_conflicto", "the same action again")


def test_nothing_else_is_evaluated_nor_decided_before(guardia: Guardia) -> None:
    found = guardia.toca()
    entry = guardia.mesa.signal()
    guardia.mesa.cover(entry)
    guardia.actua(found)
    before = guardia.mesa.count()
    result = guardia.mesa.evaluate("PR5")
    check("PR5", getattr(result, "motivo", None) == "actuacion_pendiente", f"{result}")
    waits = guardia.mesa.decide(entry, "PR5")
    check("PR5", waits.espera == "actuacion_pendiente", f"{waits}")
    check("PR5", guardia.mesa.count() == before, "something was evaluated")
    # and the first thing that svc-risk does with a request is to take it in
    accepted("PR5", "a try", lambda: guardia.tareas.decidir(guardia.tareas.solicitudes()[0]))
    check("PR5", guardia.estados() == [["aplicada", "integrada"]], f"{guardia.estados()}")
    accepted("PR5", "the next", lambda: guardia.tareas.decidir(guardia.tareas.solicitudes()[0]))
    result = guardia.mesa.conn.execute(
        "SELECT record::jsonb ->> 'result' FROM trading.risk_decisions WHERE intent_id = %s",
        (entry["intent_id"],),
    ).fetchone()
    check("PR5", result == ("rechazada",), f"an entry with the daily limit: {result}")


def test_the_base_admits_no_other_evaluation_meanwhile(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the library believes."""
    entry = guardia.mesa.signal()
    guardia.mesa.cover(entry)
    guardia.actua(guardia.toca())
    monkeypatch.setattr(riesgo, "APLICADA", "SELECT NULL::text WHERE %s::int8 IS NULL")
    service, memory = guardia.mesa.servicio(), guardia.mesa.memoria
    key = entry["intent_id"]
    asked = (entry["kind"], key, guardia.mesa.requests[key]["request_sha256"])
    for what, run in (
        ("an evaluation", lambda c: riesgo.evaluar_cuenta(c, service, memory)),
        ("a decision", lambda c: riesgo.decidir_intencion(c, service, memory, *asked)),
    ):
        refused("PR5", what, lambda r=run: r(guardia.mesa.service), because="actuacion_pendiente")
    check("PR5", guardia.estados() == [["aplicada"]], f"{guardia.estados()}")


def test_the_base_only_admits_that_evaluation(
    guardia: Guardia, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the library sends: the same snapshot, state, set, limits, code and result."""
    found = guardia.toca()
    guardia.actua(found)
    good = actuaciones.solicitud

    def sha(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    def snapshot(request: dict[str, Any]) -> None:
        request["snapshot"] += " "
        request["snapshot_sha256"] = sha(request["snapshot"])

    def state(request: dict[str, Any]) -> None:
        text = json.dumps(json.loads(request["state"]["text"]) | {"daily_limit_until": None})
        request["state"] |= {"text": text, "sha256": sha(text)}

    def code(request: dict[str, Any]) -> None:
        record = json.loads(request["record"])
        record["capa"]["f4"] = "0" * 64
        request["record"] = json.dumps(record)
        request["record_sha256"] = sha(request["record"])

    def later(request: dict[str, Any]) -> None:
        request["at"] = to_rfc3339(found.visto + SEC)

    changes: list[tuple[Callable[[dict[str, Any]], None], str]] = [
        (snapshot, "is not the one of"),
        (state, "is not the one of"),
        (code, "is not the one of"),
        (lambda r: r.update(limits_sha256="0" * 64), "is not the one of"),
        (lambda r: r.update(parameters_sha256="0" * 64), "is not the one of"),
        (lambda r: r.update(base_seq=r["base_seq"] - 1), "is not the one of"),
        (later, "instante_ajeno"),
        (lambda r: r.update(actions=[{"audit_id": "x"}]), "is not the one of"),
        (lambda r: r.update(parameter_set={"version": "x"}), "is not the one of"),
    ]
    memory = guardia.mesa.memoria
    for change, because in changes:

        def tampered(c: Callable[..., None] = change, **given: Any) -> dict[str, Any]:
            request = good(**given)
            c(request)
            return request

        monkeypatch.setattr(actuaciones, "solicitud", tampered)
        refused(
            "PR5",
            f"another evaluation ({because})",
            lambda: integrar(guardia.tareas.conn, guardia.mesa.servicio(), memory),
            because=because,
        )
    sent: list[dict[str, Any]] = []

    def kept(**given: Any) -> dict[str, Any]:
        sent.append(good(**given))
        raise RuntimeError("only to have it")

    monkeypatch.setattr(actuaciones, "solicitud", kept)
    with pytest.raises(RuntimeError):
        integrar(guardia.tareas.conn, guardia.mesa.servicio(), memory)
    monkeypatch.undo()
    repeated = "SELECT ops.assert_repeated(%s, %s, %s)"
    given = (guardia.mesa.conn, repeated, ident(found))
    at = accepted("PR5", "the same one", lambda: call(*given, "evaluar", Jsonb(sent[0])))
    check("PR5", at == found.visto, f"{at}")
    refused(
        "PR5",
        "a decision",
        lambda: call(*given, "decidir", Jsonb(sent[0])),
        because="is not the one of",
    )
    check("PR5", guardia.estados() == [["aplicada"]], f"{guardia.estados()}")

    def alone() -> None:  # an evaluation that names an action when none waits
        with locked(guardia.tareas.conn, guardia.paper, "riesgo") as at:
            request = {"evaluation_id": str(uuid.uuid4()), "at": to_rfc3339(at),
                       "watchdog_action": "0" * 64, "state": {}, "effects": [],
                       "actions": []}  # fmt: skip
            call(guardia.tareas.conn, "SELECT trading.record_evaluation(%s, %s)",
                 guardia.paper, Jsonb(request))  # fmt: skip

    guardia.evalua()
    refused("PR5", "the evaluation of an action that does not wait", alone, because="actuacion")


def test_two_actions_from_the_same_state(guardia: Guardia) -> None:
    """The first one that was seen goes in; the other no longer starts from the last state."""
    first = guardia.toca()
    check("PR6", first.paradas == ("limite_diario",), f"{first.paradas}")
    guardia.actua(first)
    with guardia.rota():
        second = guardia.observa()
    check("PR6", second is not None and second.paradas == ("parada_general",), f"{second}")
    assert second is not None
    guardia.actua(second)
    guardia.evalua()
    expected = [["aplicada", "integrada"], ["aplicada", "en_conflicto"]]
    check("PR5", guardia.estados() == expected, f"{guardia.estados()}")
    check("PR6", guardia.parada(), "the halt of the second one is gone")


def test_a_ledger_that_does_not_give_its_balances(guardia: Guardia) -> None:
    """The watchdog replays it by itself; nothing financial comes out of it (§6.10.2), so there is
    no breach although the price touches a limit."""
    ledger = dataclasses.replace(guardia.memoria.seguidor, resultado=Resultado(False, "e", "x"))
    guardia.memoria = dataclasses.replace(guardia.memoria, seguidor=ledger)
    guardia.precio("60")
    guardia.mesa.supervised()
    found = guardia.observa()
    check("PR6", found is None, f"{found}")


def test_what_svc_risk_found_in_its_audit_is_not_lost(guardia: Guardia) -> None:
    """The snapshot of the watchdog does not tell it to the F4: the next evaluation does."""
    guardia.actua(guardia.toca())
    seen = guardia.tareas.auditoria or auditar(guardia.mesa.conn, guardia.paper, LIMITS)
    guardia.tareas.auditoria = dataclasses.replace(
        seen, hasta=seen.hasta + 1, completa=True, diferencias=(riesgo.Diferencia("e", ("foto",)),)
    )
    done, _ = integrar(guardia.tareas.conn, guardia.tareas._servicio(), guardia.tareas.memoria)
    check("PR5", done is not None and done.conflicto is None, f"{done}")
    row = guardia.mesa.conn.execute(
        "SELECT record::jsonb #>> '{capa,auditoria,hasta}' FROM trading.risk_evaluations"
        " WHERE paper_account_id = %s ORDER BY seq DESC LIMIT 1",
        (guardia.paper,),
    ).fetchone()
    check("PR6", row == (str(seen.desde),), f"it covers up to {row}, and began at {seen.desde}")


@pytest.mark.parametrize(
    ("measure", "blocks", "sees"),
    [
        ("0", [], {"limite_diario", "halt_dd", "parada_general"}),
        ("0", ["cuenta_a_medias"], {"parada_general"}),
        ("0", ["stops_sin_supervisar"], {"parada_general"}),
        (None, [], {"parada_general"}),
        ("0", ["foto_invalida"], set()),
    ],
)
def test_what_an_evaluation_could_see(
    guardia: Guardia, measure: str | None, blocks: list[str], sees: set[str]
) -> None:
    """A financial halt needs its measure, over a valuation that counts; and any of them, a
    snapshot."""
    at = guardia.mesa.now()
    guardia.evalua()
    conn = guardia.mesa.conn
    evaluation, _, record, *_ = guardia.mesa.stored()
    said = json.loads(record)
    said["evaluacion"]["measures"] |= {"loss": measure, "drawdown": measure}
    said["evaluacion"]["account_blocks"] = blocks
    rewrite(guardia.mesa, "risk_evaluations", "record", evaluation, record, json.dumps(said))
    for name in ("limite_diario", "halt_dd", "parada_general"):
        given = {"cuenta": guardia.paper, "visto": at, "faltan": [name]}
        could = conn.execute(actuaciones.PUDO_VERLA, given).fetchone() == (True,)
        check("PR6", could == (name in sees), f"{name}, {measure} and {blocks}: {could}")
        given["visto"] = guardia.mesa.now()
        later = conn.execute(actuaciones.PUDO_VERLA, given).fetchone()
        check("PR6", later == (False,), f"{name}: one of before the breach contradicts it")


def test_a_halt_that_the_f4_already_took_away_was_seen(guardia: Guardia) -> None:
    """§7.7.7: it was in a state since then, although it is not in the last one."""
    with guardia.rota():
        found = guardia.observa()
        guardia.evalua()
    assert found is not None
    check("PR6", found.paradas == ("parada_general",), f"{found.paradas}")
    guardia.evalua()
    act(guardia.mesa.conn, guardia.paper, audit_id=f"a-{uuid.uuid4().hex}", kind="reanudar_parada")
    guardia.evalua()
    check("PR6", guardia.estado().general_stop_since is None, "the owner could not take it away")
    check("PR6", guardia.acaba(found) == "atendida", f"{guardia.acaba(found)}")
    later = call(
        guardia.vigia.conn,
        "SELECT ops.unseen_breaches(%s, ARRAY['parada_general'], clock_timestamp())",
        guardia.paper,
    )
    check("PR6", later == ["parada_general"], f"one of after it was taken away: {later}")


def test_the_states_of_an_action(guardia: Guardia) -> None:
    """They go from left to right, and none back (§7.7.7)."""
    conn = guardia.mesa.conn
    evaluation = guardia.mesa.stored()[0]
    names = ("aplicada", "superada", "en_conflicto", "integrada", "resuelta")
    ways = {
        (): {"aplicada", "superada", "en_conflicto"},
        ("aplicada",): {"en_conflicto", "integrada"},
        ("superada",): set(),
        ("en_conflicto",): {"resuelta"},
        ("aplicada", "en_conflicto"): {"resuelta"},
        ("aplicada", "integrada"): set(),
        ("en_conflicto", "resuelta"): set(),
    }

    def move(action: str, state: str) -> None:
        proof = evaluation if state == "integrada" else None
        with locked(conn, guardia.paper, "riesgo"):
            sql = "SELECT ops.move_action(%s, %s, 'x', %s, clock_timestamp())"
            call(conn, sql, action, state, proof)

    for path, allowed in ways.items():
        for last in names:
            action = hashlib.sha256(f"{path}{last}{guardia.paper}".encode()).hexdigest()
            conn.execute(
                "INSERT INTO ops.watchdog_actions (action_id, paper_account_id, cause, request,"
                " recorded_at) VALUES (%s, %s, 'sin_evidencia', '{}', clock_timestamp())",
                (action, guardia.paper),
            )
            for state in path:
                move(action, state)
            what = f"{path} to {last}"
            if last in allowed:
                accepted("PR5", what, lambda a=action, s=last: move(a, s))
            else:
                refused("PR5", what, lambda a=action, s=last: move(a, s), because="does not go")


def test_the_actions_of_the_owner_wait_for_it(guardia: Guardia) -> None:
    """The evaluation of the watchdog had none: they go in the next one, which comes at once."""
    found = guardia.toca()
    audit = f"a-{uuid.uuid4().hex}"
    act(guardia.mesa.conn, guardia.paper, audit_id=audit, kind="reiniciar_pico")
    guardia.actua(found)
    guardia.evalua()
    given = guardia.mesa.conn.execute(
        "SELECT r.evaluation_id <> s.evaluation_id FROM trading.owner_action_results r,"
        " ops.watchdog_action_states s"
        " WHERE r.audit_id = %s AND r.paper_account_id = %s AND s.action_id = %s"
        " AND s.state = 'integrada'",
        (audit, guardia.paper, ident(found)),
    ).fetchall()
    check("PR5", given == [(True,)], f"the action of the owner: {given}")


def test_the_halt_stays_until_every_action_ends(guardia: Guardia) -> None:
    lost = guardia.pierde()
    check("PR6", guardia.parada(), "without evidence there is no halt")
    check("PR5", guardia.pierde() == lost, "the same one is another")
    found = guardia.toca()
    guardia.actua(found)
    guardia.evalua()
    expected = [["en_conflicto"], ["aplicada", "integrada"]]
    check("PR5", guardia.estados() == expected, f"{guardia.estados()}")
    check("PR6", guardia.parada(), "the halt of the other action is gone")
    other = guardia.pierde("b")
    guardia.resuelve(lost)
    check("PR6", guardia.parada(), "the halt of the last one is gone")
    guardia.resuelve(other)
    check("PR5", not guardia.parada(), "the halt stays without any action")


def test_an_action_says_all_that_repeats_it(guardia: Guardia) -> None:
    found = guardia.toca()
    good, conn = json.loads(found.peticion("riesgo_parado")), guardia.vigia.conn
    later = to_rfc3339(found.visto + timedelta(hours=1))
    wrong: list[tuple[str, dict[str, Any], str | None, str]] = [
        ("of another account", {"cuenta": guardia.paper + 1}, found.foto, "of the account"),
        ("without halts", {"paradas": []}, found.foto, "does not say"),
        ("with another halt", {"paradas": ["pausa"]}, found.foto, "does not say"),
        ("of later", {"visto": later}, found.foto, "does not say"),
        ("with another snapshot", {}, found.foto + " ", "does not say"),
        ("without its snapshot", {}, None, "does not say"),
        ("without its origin", {"causa": "sin_evidencia"}, None, "may have been lost"),
        *(
            (f"without {name}", {name: None}, found.foto, "does not say")
            for name in (
                "visto",
                "estado_base",
                "estado_base_sha256",
                "estado_sha256",
                "parametros_sha256",
                "limites_sha256",
                "f4_sha256",
            )
        ),
    ]
    for change in ({"estado_base_sha256": "0" * 64}, {"estado_base": good["estado_base"] - 1}):
        other = json.dumps(good | change)
        state = accepted("PR5", "from another state", lambda o=other: actuar(
            conn, guardia.paper, o, found.foto))  # fmt: skip
        check("PR6", state == "en_conflicto", f"from a state that is not the last one: {state}")
        guardia.resuelve(hashlib.sha256(other.encode()).hexdigest())
    before = guardia.estados()
    for what, change, foto, because in wrong:
        text = json.dumps(good | change)

        def run(t: str = text, f: str | None = foto) -> None:
            actuar(conn, guardia.paper, t, f)

        refused("PR5", f"an action {what}", run, because=because)
    check("PR5", guardia.estados() == before and not guardia.parada(), f"{guardia.estados()}")


def test_who_moves_an_action(guardia: Guardia) -> None:
    lost = guardia.pierde()
    watch, risk = guardia.vigia.conn, guardia.tareas.conn
    alone = "a conflict of one that does not wait"
    refused("PR5", alone, lambda: conflicto(guardia, lost), because="waits")
    refused("PR5", "resolving another", lambda: guardia.resuelve("0" * 64), because="conflict")
    found = guardia.toca()
    guardia.actua(found)
    applied = ident(found)
    refused("PR6", "resolving one applied", lambda: guardia.resuelve(applied), because="conflict")

    def as_service(conn: psycopg.Connection, sql: str) -> Callable[[], Any]:
        return lambda: call(conn, sql, guardia.paper, lost)

    act_sql = "SELECT ops.watchdog_act(%s, %s, NULL)"
    resolve = "SELECT ops.resolve_watchdog(%s, %s, 'x')"
    for conn, sql in ((risk, act_sql), (risk, resolve), (watch, resolve)):
        refused("PR5", sql, as_service(conn, sql), because="permission denied")


def test_an_alert_is_taken_once(guardia: Guardia) -> None:
    guardia.pierde()
    conn, run = guardia.vigia.conn, guardia.vigia.run_id
    deliver = "SELECT ops.deliver_alert(%s, %s)"
    mine: list[tuple[str, int]] = []
    while not mine:  # the queue is of every account
        claimed = call(conn, "SELECT ops.claim_events('alertas', %s, 100)", run)
        check("PR5", bool(claimed), "its alert is not claimed")
        for given in claimed:
            one = (given["event_id"], given["attempt"])
            accepted("PR5", "a delivery", lambda o=one: call(conn, deliver, *o))
            if given["paper_account_id"] == guardia.paper and "sin_evidencia" in given["payload"]:
                mine.append(one)
    rows = guardia.mesa.conn.execute(
        "SELECT o.payload = e.payload, r.outcome FROM ops.telegram_outbox o"
        " JOIN ops.events e USING (event_id) JOIN ops.event_results r USING (event_id)"
        " WHERE o.event_id = %s",
        (mine[0][0],),
    ).fetchall()
    check("PR5", rows == [(True, "completado")], f"{rows}")
    refused("PR5", "the same alert again", lambda: call(conn, deliver, *mine[0]))
    refused("PR5", "none", lambda: call(conn, deliver, uuid.uuid4(), 1), because="no alert")
    to = consumer()
    call(
        guardia.mesa.conn,
        "SELECT ops.emit_event(%s, NULL, NULL, 'prueba', %s, %s, 'c', NULL, '{}', false)",
        guardia.paper,
        to,
        f"prueba:{to}",
    )
    (event,) = call(conn, "SELECT ops.claim_events(%s, %s, 1)", to, run)
    taken = (event["event_id"], event["attempt"])
    refused("PR5", "of another queue", lambda: call(conn, deliver, *taken), because="no alert")
