"""Mutation testing of the layer of the risk in PostgreSQL (02 §7.5.13; F5-E5a).

Each mutant changes what the ``0009`` or the ``0010`` installed in the database of the tests
(one of its functions, by one or more replacements, or drops some of its triggers or of its keys
that the commit checks), runs the tests of its group with the plugin
``tools/mutantes_causas.py``, and puts back what it changed, also when the run fails or is
stopped; then it checks that every definition it touched is the original again.

A run is classified as in ``tools/mutantes_resultados_db.py``: a mutant is caught only when
every cause of every failure is an ``AssertionError`` that names rules R and the rule of the
mutant is among them; caught by other rules only, it is ``OTRA_REGLA``; any other end measures
nothing (``ERROR``, and the tool ends with 2). The run without a mutant must be whole and pass.

What no mutant measures: ``claim_events`` checks each event again after taking its row, because
its query may have read before the last claim was committed. Without that second check only a
race fails, and a race does not fail every time.

The groups: ``estado`` (part 1, ``tests/db/test_riesgo_db.py``), ``vidas`` (part 2,
``tests/db/test_intenciones_db.py``) and, of part 3, ``asiento``
(``tests/db/test_asiento_db.py``), ``reglas`` (``tests/db/test_asiento_reglas_db.py``),
``componentes`` (``tests/db/test_componentes_db.py``) and ``sucesos``
(``tests/db/test_sucesos_db.py``); and ``procesos``, of the ``0010`` and of what the ``0009``
does with it (F5-E6a, ``tests/db/test_procesos_db.py``), each of whose mutants runs only the
tests that it names, like those of ``recorrido`` (``tests/db/test_recorrido_db.py``).
``--parte i/n`` measures one of n parts of a group.

It runs only against a database said to be the one of the tests: ``KBOT_TEST_DB=1`` and the
host given with ``--destino``; it never takes a host by default. Usage, in the CI (never while
other tests use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_riesgo_db --destino /var/run/postgresql \\
        --grupo vidas --parte 1/3
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import psycopg

from tools import mutantes_riesgo as base
from tools.grant_policy import (
    PROCESS_INSERT_ONLY,
    QUIET_TABLES,
    RISK_BOOKING_TABLES,
    RISK_FEE_TABLES,
    RISK_LIFE_TABLES,
    RISK_OWNER_TABLES,
    RISK_STATE_TABLES,
    RISK_TABLES,
)
from tools.mutantes_alimento_db import _part
from tools.mutantes_ledger_db import DATABASE, PYTEST, _connect, _function
from tools.mutantes_resultados_db import Run, classify
from tools.sql_guard import DEFERRED_KEYS

REPO = Path(__file__).resolve().parents[1]
MIGRATIONS = tuple(
    REPO / "migrations" / "versions" / f"{name}.sql"
    for name in ("0009_riesgo", "0010_procesos", "0012_kraken_simulado", "0013_simulado")
)
TESTS = {
    "estado": "tests/db/test_riesgo_db.py",
    "vidas": "tests/db/test_intenciones_db.py",
    "asiento": "tests/db/test_asiento_db.py",
    "reglas": "tests/db/test_asiento_reglas_db.py",
    "componentes": "tests/db/test_componentes_db.py",
    "sucesos": "tests/db/test_sucesos_db.py",
    "procesos": "tests/db/test_procesos_db.py",
    "actuaciones": "tests/db/test_actuaciones_db.py",
    "comisiones": "tests/db/test_comisiones_db.py",
    "recorrido": "tests/db/test_recorrido_db.py",
    "silencios": "tests/db/test_silencios_db.py",
    "supuestos": "tests/db/test_index_5_db.py",
    "renuncia": "tests/db/test_resolucion_db.py",
    "declaraciones": "tests/db/test_declaraciones_db.py",
    "objeciones": "tests/db/test_objeciones_db.py",
    "kraken": "tests/db/test_kraken_simulado_db.py",
}
CURRENCY = "ledger.check_currency()"
FOREIGN_SET = "trading.reject_foreign_parameters()"
CANDLE = "trading.check_target_candle()"
ASSERT_CLASS = "trading.assert_class(text)"
LOCK = "trading.lock_account(int8, text)"
ASSERT_LOCK = "trading.assert_lock(int8, text[])"
EMIT = "ops.emit_event(int8, text, text, text, text, text, text, uuid, text, bool)"
IS_NEW = "trading.account_is_new(int8)"
WRITE = "trading.write_evaluation(int8, text, jsonb)"
RECORD = "trading.record_evaluation(int8, jsonb)"
OWNER_ACTION = "trading.record_owner_action(int8, jsonb)"
WRITE_HALT = "ops.write_halt(int8, text, bool, text)"
SET_HALT = "ops.set_halt(int8, text, bool, text)"
OWNER_HALT = "ops.owner_halt(int8, bool, text)"
FAIL = "ops.fail_event(uuid, int4, text)"
CLAIM = "ops.claim_events(text, text, int4)"
FINISH = "ops.finish_event(uuid, int4, text, text)"
RESOLVE = "ops.resolve_event(uuid, text)"
IS_DUST = "trading.is_dust(numeric, numeric, numeric, numeric, numeric)"
LAST_BID = "trading.last_bid(text, int8, timestamptz)"
OPEN_QUANTITY = "trading.open_quantity(int8, text)"
PENDING_CLOSE = "trading.pending_close(uuid)"
RESERVED_CASH = "trading.reserved_cash(int8, text)"
INTENT_STATE = "trading.intent_state(text)"
INTENT_VIEW = "trading.intent_view(text)"
RELEASE = "trading.release_reservation(int8, uuid, text, text)"
EXPIRE = "trading.expire_reservation(int8, uuid)"
REGISTER = "trading.register_intent(int8, jsonb)"
FIND = "trading.find_intent(int8, text, text, text)"
REFUSE = "trading.refuse_intent(int8, text, text)"
AUTHORIZE = "trading.authorize(int8, jsonb)"
CONSUME = "trading.consume(int8, text, int8)"
EXCLUSION = "trading.check_exclusion()"
ONE_ANSWER = "trading.check_one_answer()"
PENDING = "trading.check_pending_close()"
CHECK_KNOWN = "trading.check_known(timestamptz, uuid, timestamptz, timestamptz, int8, timestamptz)"
NAMES = "trading.names_components(int8, text, text)"
ADD_TO_RESULT = "trading.add_to_result(int8, text, text[], jsonb)"
WATERMARK = "trading.advance_watermark(int8, timestamptz)"
SETTLE_CLOSES = "trading.settle_closes(int8, text, uuid, text, text, numeric, numeric, timestamptz)"
WRITE_CROSSING = "trading.write_crossing(int8, timestamptz, jsonb)"
CROSSING = "trading.record_crossing(int8, jsonb)"
START_LIFE = "trading.start_life(int8, timestamptz, text, timestamptz, bool, jsonb)"
REQUEST_HASH = "trading.request_hash(jsonb)"
WRITE_LOT = "trading.write_lot(int8, timestamptz, uuid, jsonb)"
SETTLE = "trading.settle_lot(int8, jsonb)"
FUNDING_VIEW = "trading.funding_view(int8, text, timestamptz)"
SUPPOSED = "trading.supposed_mark(text, timestamptz, bool, int8, timestamptz)"
WRITE_FUNDING = "trading.write_funding(int8, timestamptz, uuid, jsonb, int8)"
FUNDING = "trading.book_funding(int8, jsonb)"
CHECK_EVENT = "trading.check_component_event(uuid, int4)"
COMPONENT_VIEW = "trading.component_view(uuid)"
COMPONENT = "trading.settle_component(int8, jsonb)"
RELEASE_LIFE = "trading.release_life(int8, uuid)"
BRIDGE = "trading.record_bridge(int8, jsonb)"
FEES = "trading.record_fees(jsonb)"
QUIET = "market.record_quiet(jsonb)"
TRADE_KNOWN = "market.trade_known(text, text, timestamptz, int8)"
BALANCE = "trading.position_balance(int8, text, text)"
COMPETE = "trading.compete(timestamptz, timestamptz, int8)"
IS_BRANCH = "trading.is_branch(timestamptz[], text[], int8)"
BREAKS_CAUSE = "trading.breaks_cause(uuid)"
IN_ORDER = "trading.in_order(int8, text, timestamptz, uuid)"
INSTANTS = "trading.funding_instants(text, timestamptz, timestamptz)"
BOOK_IN_FORCE = "trading.book_in_force(text, text, int8, timestamptz, int8, timestamptz, int8)"
LOT_VIEW = "trading.lot_view(uuid, text)"
POSITION_STOP = "trading.check_position_stop()"
CONSUMED_ALIVE = "trading.check_consumed_alive()"
RELEASED = "trading.check_released()"
CALLING = "ops.calling_service()"
ASSERT_SESSION = "ops.assert_session(int8, text)"
THIS_CONNECTION = "ops.this_connection()"
IS_HALF = "trading.is_half_settled(int8)"
OPEN_ROUND = "trading.open_round(int8, text)"
BEGIN_SESSION = "ops.begin_session(int8, text)"
BEAT = "ops.beat(int8, text)"
STARTUP = "ops.record_startup(int8, bool, text)"
ALERT = "ops.raise_alert(int8, text, text, text, text)"
AFTER_BOOKING = "trading.after_booking()"
STEP = "trading.record_step(int8, uuid, int8, timestamptz, bool, numeric, int4)"
IS_RESOLVED = "trading.is_resolved(uuid, int4)"
RESOLUTION_VIEW = "trading.resolution_view(text, timestamptz)"
ASK = "trading.ask_resolution(int8, jsonb)"
DECLARE = "trading.declare_input(int8, jsonb)"
DECLARED_VIEW = "trading.declared_view(text)"
UP_TO_DATE = "trading.is_up_to_date(uuid, int8, timestamptz)"
APPLY = "trading.apply_resolution(int8, text, int8, jsonb)"
LATE = "trading.late_crossing(int8, timestamptz, text, text, timestamptz)"
SUPERVISE = "trading.supervise(int8, int8, timestamptz)"
NOTE = "trading.note_crossing(int8, timestamptz, text, text, text, timestamptz, bool)"
PATH = "trading.path_result(timestamptz, timestamptz, int4, timestamptz[], timestamptz)"
JUDGE = "trading.judge_step(uuid, int8)"
TIMES = "trading.record_times(int8, uuid, int8, jsonb)"
CONFIRM = "trading.confirm_step(int8, uuid, int8, timestamptz)"
APPLIED = "ops.applied_action(int8)"
REPEATED = "ops.assert_repeated(text, text, jsonb)"
MOVE = "ops.move_action(text, text, text, uuid, timestamptz)"
UNSEEN = "ops.unseen_breaches(int8, text[], timestamptz)"
ACT = "ops.watchdog_act(int8, text, text)"
CONFLICT = "ops.watchdog_conflict(int8, text, text)"
RESOLVE_ACTION = "ops.resolve_watchdog(int8, text, text)"
DELIVER = "ops.deliver_alert(uuid, int4)"
MARKET_FEES = "market.record_fees(jsonb)"
LAST_FEES = "market.last_fees()"
OBJECT = "market.object_results(date)"
PRUNE = "market.feed_prune_day(date)"
FUNCTIONS = (
    ASSERT_CLASS,
    LOCK,
    ASSERT_LOCK,
    EMIT,
    IS_NEW,
    WRITE,
    RECORD,
    OWNER_ACTION,
    WRITE_HALT,
    SET_HALT,
    OWNER_HALT,
    FAIL,
    CLAIM,
    FINISH,
    RESOLVE,
    IS_DUST,
    LAST_BID,
    OPEN_QUANTITY,
    PENDING_CLOSE,
    RESERVED_CASH,
    INTENT_STATE,
    INTENT_VIEW,
    RELEASE,
    EXPIRE,
    REGISTER,
    FIND,
    REFUSE,
    AUTHORIZE,
    CONSUME,
    EXCLUSION,
    ONE_ANSWER,
    PENDING,
    CHECK_KNOWN,
    NAMES,
    ADD_TO_RESULT,
    WATERMARK,
    ALERT,
    SETTLE_CLOSES,
    WRITE_CROSSING,
    CROSSING,
    START_LIFE,
    REQUEST_HASH,
    WRITE_LOT,
    SETTLE,
    FUNDING_VIEW,
    SUPPOSED,
    WRITE_FUNDING,
    FUNDING,
    CHECK_EVENT,
    COMPONENT_VIEW,
    COMPONENT,
    RELEASE_LIFE,
    BRIDGE,
    FEES,
    BALANCE,
    COMPETE,
    IS_BRANCH,
    BREAKS_CAUSE,
    IN_ORDER,
    INSTANTS,
    BOOK_IN_FORCE,
    LOT_VIEW,
    POSITION_STOP,
    CONSUMED_ALIVE,
    RELEASED,
    CALLING,
    THIS_CONNECTION,
    ASSERT_SESSION,
    IS_HALF,
    OPEN_ROUND,
    BEGIN_SESSION,
    BEAT,
    STARTUP,
    AFTER_BOOKING,
    STEP,
    LATE,
    NOTE,
    PATH,
    JUDGE,
    TIMES,
    CONFIRM,
    SUPERVISE,
    APPLIED,
    REPEATED,
    MOVE,
    UNSEEN,
    ACT,
    CONFLICT,
    RESOLVE_ACTION,
    DELIVER,
    MARKET_FEES,
    LAST_FEES,
    QUIET,
    TRADE_KNOWN,
    IS_RESOLVED,
    RESOLUTION_VIEW,
    ASK,
    DECLARE,
    DECLARED_VIEW,
    UP_TO_DATE,
    APPLY,
    OBJECT,
    PRUNE,
    CURRENCY,
    FOREIGN_SET,
    CANDLE,
)


def _named(tables: tuple[str, ...], suffix: str) -> tuple[str, ...]:
    return tuple(f"{table.split('.')[1]}_{suffix}" for table in tables)


ROW_TRIGGERS = _named(RISK_STATE_TABLES, "solo_insercion")
TRUNCATE_TRIGGERS = _named(RISK_STATE_TABLES, "sin_vaciado")
LIFE_ROW_TRIGGERS = _named(RISK_LIFE_TABLES, "solo_insercion")
LIFE_TRUNCATE_TRIGGERS = _named(RISK_LIFE_TABLES, "sin_vaciado")
_BOOKING = (*RISK_BOOKING_TABLES, *RISK_FEE_TABLES)
BOOKING_ROW_TRIGGERS = _named(_BOOKING, "solo_insercion")
BOOKING_TRUNCATE_TRIGGERS = _named(_BOOKING, "sin_vaciado")
OWNER_ROW_TRIGGERS = _named(RISK_OWNER_TABLES, "solo_insercion")
OWNER_TRUNCATE_TRIGGERS = _named(RISK_OWNER_TABLES, "sin_vaciado")
PROCESS_ROW_TRIGGERS = _named(PROCESS_INSERT_ONLY, "solo_insercion")
PROCESS_TRUNCATE_TRIGGERS = _named(PROCESS_INSERT_ONLY, "sin_vaciado")
_PATH = ("trading.crossings", "trading.step_times", "trading.step_confirmations")
PATH_ROW_TRIGGERS = _named(_PATH, "solo_insercion")
PATH_TRUNCATE_TRIGGERS = _named(_PATH, "sin_vaciado")
QUIET_ROW_TRIGGERS = _named(QUIET_TABLES, "solo_insercion")
QUIET_TRUNCATE_TRIGGERS = _named(QUIET_TABLES, "sin_vaciado")
BOOKED = {"ledger.events": "events_a_medias", "trading.lots": "lots_a_medias"}
OF_THE_EXCHANGE = (  # of the 0012
    "accounts_de_su_moneda",
    "parameter_sets_de_su_exchange",
    "lots_con_su_vela",
    "component_events_con_su_vela",
)
DEFERRED = (
    "risk_reservations_exclusion",
    "paper_positions_exclusion",
    "risk_decisions_una_respuesta",
    "intent_refusals_una_respuesta",
    "close_reservations_pendiente",
    "position_states_pendiente",
    "paper_positions_stop",
    "consumptions_viva",
    "life_releases_sin_vida",
)
TRIGGERS = (
    *ROW_TRIGGERS,
    *TRUNCATE_TRIGGERS,
    *LIFE_ROW_TRIGGERS,
    *LIFE_TRUNCATE_TRIGGERS,
    *BOOKING_ROW_TRIGGERS,
    *BOOKING_TRUNCATE_TRIGGERS,
    *OWNER_ROW_TRIGGERS,
    *OWNER_TRUNCATE_TRIGGERS,
    *QUIET_ROW_TRIGGERS,
    *QUIET_TRUNCATE_TRIGGERS,
    *DEFERRED,
    *PROCESS_ROW_TRIGGERS,
    *PROCESS_TRUNCATE_TRIGGERS,
    *BOOKED.values(),
    *OF_THE_EXCHANGE,
)

# the foreign keys of the events of a component that the commit checks, by the table they refer
# to, and the rules of their rows
COMPONENT_EVENTS = ("trading", "component_events")
ROW_RULES = ("component_events_clase", "component_events_una_vez")
KEYS = (*sorted(".".join(table) for table in DEFERRED_KEYS[COMPONENT_EVENTS]), *ROW_RULES)

# what the base looks like to the tool: the functions, each trigger with its table, and each
# key by the table it refers to, or each rule by its name
Named = dict[str, tuple[str, str]]
State = tuple[tuple[str, ...], Named, Named]
Changes = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Mutant:
    number: str
    name: str
    rule: str  # the rule R, or PR, of the tests that must catch it
    function: str | None = None  # a function changed by these replacements, each found once,
    changes: Changes = ()
    drop: tuple[str, ...] = ()  # or triggers dropped
    keys: tuple[str, ...] = ()  # and keys or rules dropped, by their name in KEYS
    only: str = ""  # the tests of its group that run, as in -k: all, if none are said


def _one(number: str, name: str, rule: str, function: str, old: str, new: str) -> Mutant:
    return Mutant(number, name, rule, function, ((old, new),))


MUTANTS = (
    # R1: the chain
    _one(
        "K01",
        "una evaluación que no sale del último estado",
        "R1",
        WRITE,
        "    IF (p_request ->> 'base_seq')::int4 IS DISTINCT FROM v_last.seq THEN",
        "    IF false THEN",
    ),
    _one(
        "K02",
        "una versión que no sigue a la anterior",
        "R1",
        WRITE,
        "    IF v_changed AND v_version IS DISTINCT FROM",
        "    IF false AND v_version IS DISTINCT FROM",
    ),
    _one(
        "K03",
        "la huella del estado sin comprobar",
        "R1",
        WRITE,
        "    IF p_request -> 'state' ->> 'sha256' IS DISTINCT FROM",
        "    IF false AND p_request -> 'state' ->> 'sha256' IS DISTINCT FROM",
    ),
    _one(
        "K04",
        "la huella del registro sin comprobar",
        "R1",
        WRITE,
        "        OR p_request ->> 'record_sha256' IS DISTINCT FROM",
        "        OR false AND p_request ->> 'record_sha256' IS DISTINCT FROM",
    ),
    _one(
        "K05",
        "la huella de la foto sin comprobar",
        "R1",
        WRITE,
        "        OR p_request ->> 'snapshot_sha256' IS DISTINCT FROM",
        "        OR false AND p_request ->> 'snapshot_sha256' IS DISTINCT FROM",
    ),
    _one(
        "K06",
        "una cuenta nueva que no lo es",
        "R1",
        WRITE,
        "        IF NOT trading.account_is_new(p_paper_account) THEN",
        "        IF false THEN",
    ),
    _one(
        "K07",
        "un estado roto como partida",
        "R1",
        WRITE,
        "            OR v_last.state_sha256 <>"
        " encode(sha256(convert_to(v_last.state, 'UTF8')), 'hex') THEN",
        " THEN",
    ),
    _one(
        "K08",
        "un estado perdido que se da por fiable",
        "R1",
        WRITE,
        "        IF NOT coalesce((v_state ->> 'unreliable')::bool, false)"
        " AND v_restored IS NULL THEN",
        "        IF false THEN",
    ),
    _one(
        "K09",
        "una copia rechazada que cuenta como aplicada",
        "R1",
        WRITE,
        "        IF (v_item ->> 'applied')::bool THEN",
        "        IF true THEN",
    ),
    _one(
        "K10",
        "una acción pendiente sin resultado",
        "R1",
        WRITE,
        "    IF v_given IS DISTINCT FROM v_pending THEN",
        "    IF false THEN",
    ),
    _one(
        "K11",
        "el resultado de una acción de otra clase",
        "R1",
        WRITE,
        "        IF v_action.kind IS DISTINCT FROM v_item ->> 'kind' THEN",
        "        IF false THEN",
    ),
    _one(
        "K12",
        "la versión restaurada sin contar",
        "R1",
        WRITE,
        "                v_restored := greatest(v_restored, "
        "(v_action.restored::jsonb ->> 'version')::int4);",
        "                v_restored := 0;",
    ),
    _one(
        "K13",
        "una cuenta con más eventos dada por nueva",
        "R1",
        IS_NEW,
        "    RETURN v_events IS NOT DISTINCT FROM ARRAY['apertura'];",
        "    RETURN v_events[1] IS NOT DISTINCT FROM 'apertura';",
    ),
    _one(
        "K14",
        "una cuenta con evaluaciones dada por nueva",
        "R1",
        IS_NEW,
        "        RETURN false;",
        "        v_events := NULL;",
    ),
    # R1: the snapshot kept
    _one(
        "K15",
        "todas las fotos guardadas",
        "R1",
        WRITE,
        "    v_keep := p_kind = 'decidir' OR",
        "    v_keep := true OR",
    ),
    _one(
        "K16",
        "la primera foto de un proceso sin guardar",
        "R1",
        WRITE,
        "        OR v_previous.run_id IS DISTINCT FROM p_request ->> 'run_id'\n",
        "",
    ),
    _one(
        "K17",
        "la primera foto de una hora sin guardar",
        "R1",
        WRITE,
        "\n        OR date_trunc('hour', v_previous.evaluated_at) IS DISTINCT FROM"
        " date_trunc('hour', v_at)",
        "",
    ),
    _one(
        "K18",
        "la foto de una acción aplicada sin guardar",
        "R1",
        WRITE,
        "OR v_changed OR v_applied OR",
        "OR v_changed OR",
    ),
    # R2: the idempotency
    _one(
        "K19",
        "la misma evaluación con otra petición",
        "R2",
        WRITE,
        "            OR v_existing.request_sha256 <> v_request_sha256\n",
        "",
    ),
    _one(
        "K20",
        "la misma acción con otra clase",
        "R2",
        OWNER_ACTION,
        "            OR v_existing.kind IS DISTINCT FROM p_action ->> 'kind'\n",
        "",
    ),
    _one(
        "K21",
        "el mismo evento con otro contenido",
        "R2",
        EMIT,
        "        IF v_existing.payload_sha256 IS DISTINCT FROM v_sha256\n            OR",
        "        IF",
    ),
    _one(
        "K22",
        "el mismo evento para otro consumidor",
        "R2",
        EMIT,
        "\n            OR v_existing.consumer IS DISTINCT FROM p_consumer",
        "",
    ),
    # R6: the effects
    _one(
        "K23",
        "un efecto aplicado otra vez",
        "R6",
        WRITE,
        "        IF EXISTS (\n            SELECT 1 FROM trading.risk_effects f",
        "        IF false AND EXISTS (\n            SELECT 1 FROM trading.risk_effects f",
    ),
    _one(
        "K24",
        "una caducidad que no caduca nada",
        "R6",
        WRITE,
        "        ELSIF v_item ->> 'kind' = 'caducar_reserva' THEN",
        "        ELSIF false THEN",
    ),
    _one(
        "K25",
        "una petición al propietario que se pierde",
        "R6",
        WRITE,
        "        ELSIF v_item ->> 'kind' = 'peticion_propietario' THEN",
        "        ELSIF false THEN",
    ),
    # R13: the parameter set and the halts
    _one(
        "K26",
        "una evaluación con otro conjunto",
        "R13",
        WRITE,
        "    IF v_set_sha256 IS DISTINCT FROM p_request ->> 'parameters_sha256' THEN",
        "    IF false THEN",
    ),
    _one(
        "K27",
        "la huella del conjunto sin comprobar",
        "R13",
        WRITE,
        "            OR v_set ->> 'body_sha256' IS DISTINCT FROM",
        "            OR false AND v_set ->> 'body_sha256' IS DISTINCT FROM",
    ),
    _one(
        "K28",
        "la huella de la calibración sin comprobar",
        "R13",
        WRITE,
        "            OR v_set ->> 'calibration_sha256' IS DISTINCT FROM",
        "            OR false AND v_set ->> 'calibration_sha256' IS DISTINCT FROM",
    ),
    _one(
        "K29",
        "la huella de una captura sin comprobar",
        "R13",
        WRITE,
        "            IF v_item ->> 'body_sha256' IS DISTINCT FROM",
        "            IF false AND v_item ->> 'body_sha256' IS DISTINCT FROM",
    ),
    _one(
        "K30",
        "un conjunto sin sus capturas",
        "R13",
        WRITE,
        "            OR jsonb_array_length(v_set -> 'captures') = 0\n",
        "",
    ),
    _one(
        "K31",
        "la parada del watchdog puesta por el riesgo",
        "R13",
        WRITE_HALT,
        "        WHEN p_kind = 'watchdog' AND p_raised THEN ARRAY['watchdog']",
        "        WHEN p_kind = 'watchdog' AND p_raised THEN ARRAY['watchdog', 'riesgo']",
    ),
    _one(
        "K32",
        "la parada del watchdog quitada por él",
        "R13",
        WRITE_HALT,
        "        WHEN p_kind = 'watchdog' THEN ARRAY['riesgo', 'propietario']",
        "        WHEN p_kind = 'watchdog' THEN ARRAY['riesgo', 'propietario', 'watchdog']",
    ),
    _one(
        "K33",
        "la pausa del propietario quitada por el riesgo",
        "R13",
        WRITE_HALT,
        "        WHEN p_kind = 'pausa_propietario' THEN ARRAY['propietario']",
        "        WHEN p_kind = 'pausa_propietario' THEN ARRAY['propietario', 'riesgo']",
    ),
    _one(
        "K34",
        "una parada puesta dos veces",
        "R13",
        WRITE_HALT,
        "    IF p_raised IS NULL OR p_raised = coalesce(v_last, false) THEN",
        "    IF p_raised IS NULL THEN",
    ),
    _one(
        "K35",
        "la parada de otro como la de svc-risk",
        "R13",
        SET_HALT,
        "    IF p_kind IS DISTINCT FROM 'parametros' THEN",
        "    IF false THEN",
    ),
    # R8: the lock
    _one(
        "K36",
        "un instante que no es el del bloqueo",
        "R8",
        WRITE,
        "    IF (p_request ->> 'at')::timestamptz IS DISTINCT FROM v_at THEN",
        "    IF false THEN",
    ),
    _one(
        "K37",
        "el bloqueo en otro aislamiento",
        "R8",
        LOCK,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
        "    IF false THEN",
    ),
    _one(
        "K38",
        "dos cuentas o dos clases en una transacción",
        "R8",
        LOCK,
        "        IF split_part(v_held, '|', 1) <> p_paper_account::text\n"
        "            OR split_part(v_held, '|', 2) <> p_class\n"
        "        THEN",
        "        IF false THEN",
    ),
    _one(
        "K39",
        "el instante leído antes de esperar",
        "R8",
        LOCK,
        "    v_at := clock_timestamp();  -- after the two locks",
        "    v_at := transaction_timestamp();",
    ),
    _one(
        "K40",
        "la mitad alta de la cuenta sin usar",
        "R8",
        LOCK,
        "        (p_paper_account >> 32)::int4,",
        "        0,",
    ),
    _one(
        "K41",
        "el bloqueo de otra cuenta",
        "R8",
        ASSERT_LOCK,
        "        OR split_part(v_held, '|', 1) <> p_paper_account::text\n",
        "",
    ),
    _one(
        "K42",
        "la clase sin comprobar",
        "R8",
        ASSERT_LOCK,
        "    IF split_part(v_held, '|', 2) <> ALL (p_classes) THEN",
        "    IF false THEN",
    ),
    _one(
        "K43",
        "el instante de otra transacción",
        "R8",
        ASSERT_LOCK,
        "    IF v_at < transaction_timestamp() THEN",
        "    IF false THEN",
    ),
    _one(
        "K44",
        "un contexto sin su bloqueo",
        "R8",
        ASSERT_LOCK,
        "    IF v_count <> 1 THEN",
        "    IF false THEN",
    ),
    _one(
        "K45",
        "un bloqueo compartido",
        "R8",
        ASSERT_LOCK,
        " AND l.mode = 'ExclusiveLock'",
        "",
    ),
    # R9: the events
    Mutant(
        "K46",
        "una concesión viva reclamada otra vez",
        "R9",
        CLAIM,
        (
            ("c.lease_until > clock_timestamp()", "false"),
            ("            ELSIF v_claim.lease_until > v_now THEN", "            ELSIF false THEN"),
        ),
    ),
    Mutant(
        "K47",
        "un reintento sin su espera",
        "R9",
        CLAIM,
        (
            ("r.outcome = 'reintentable'", "false"),
            (
                "                IF v_result.recorded_at + least(",
                "                IF false AND v_result.recorded_at + least(",
            ),
        ),
    ),
    Mutant(
        "K48",
        "un evento terminado reclamado otra vez",
        "R9",
        CLAIM,
        (
            (
                "SELECT 1 FROM ops.event_results r WHERE r.event_id = e.event_id AND r.terminal",
                "SELECT 1 FROM ops.event_results r WHERE false",
            ),
            (
                "SELECT 1 FROM ops.event_results r"
                " WHERE r.event_id = v_event.event_id AND r.terminal",
                "SELECT 1 FROM ops.event_results r WHERE false",
            ),
            ("AND r.outcome = 'reintentable'", "AND false"),
            (
                "                IF v_result.recorded_at + least(",
                "                IF false AND v_result.recorded_at + least(",
            ),
        ),
    ),
    _one(
        "K49",
        "un noveno intento",
        "R9",
        CLAIM,
        "            IF v_claim.attempt >= 8 THEN",
        "            IF v_claim.attempt >= 9 THEN",
    ),
    _one(
        "K50",
        "los abandonos que no cuentan para el límite",
        "R9",
        CLAIM,
        "            IF v_claim.attempt >= 8 THEN",
        "            IF v_claim.attempt >= 8 AND v_result.event_id IS NOT NULL THEN",
    ),
    _one(
        "K51",
        "una reclamación que espera a otra",
        "R9",
        CLAIM,
        "        FOR UPDATE OF e SKIP LOCKED",
        "        FOR UPDATE OF e",
    ),
    _one(
        "K52",
        "un fin con la concesión vencida",
        "R9",
        FINISH,
        " OR v_claim.lease_until <= v_now",
        "",
    ),
    _one(
        "K53",
        "el fin de un intento anterior",
        "R9",
        FINISH,
        "    IF v_claim.attempt IS DISTINCT FROM p_attempt OR",
        "    IF",
    ),
    _one(
        "K54",
        "un segundo fin sin comprobar",
        "R9",
        FINISH,
        "        OR EXISTS (",
        "        OR false AND EXISTS (",
    ),
    _one(
        "K55",
        "un fin sin tomar el evento",
        "R9",
        FINISH,
        "WHERE e.event_id = p_event FOR UPDATE;",
        "WHERE e.event_id = p_event;",
    ),
    _one(
        "K56",
        "la alerta del fallo de una alerta",
        "R9",
        FAIL,
        "    IF v_event.dedupe_key LIKE 'fallido:%' THEN",
        "    IF false THEN",
    ),
    _one(
        "K57",
        "la alerta con la clave del original",
        "R9",
        FAIL,
        "        'fallido:' || p_event::text, v_event.correlation_id,",
        "        v_event.dedupe_key, v_event.correlation_id,",
    ),
    _one(
        "K58",
        "la resolución de un evento que no falló",
        "R9",
        RESOLVE,
        "    IF NOT EXISTS (",
        "    IF false AND NOT EXISTS (",
    ),
    # R10: insert-only
    Mutant("K59", "las tablas sin su solo inserción", "R10", drop=ROW_TRIGGERS),
    Mutant("K60", "las tablas sin su protección del vaciado", "R10", drop=TRUNCATE_TRIGGERS),
    # the corrections of the first review (F5E5A-02 to F5E5A-04)
    _one(
        "K61",
        "el bloqueo con una clase que no es del rol",
        "R13",
        LOCK,
        "    v_role := trading.assert_class(p_class);",
        "    v_role := p_class;",
    ),
    _one(
        "K62",
        "un contexto con la clase de otro rol",
        "R13",
        ASSERT_LOCK,
        "    v_role := trading.assert_class(split_part(v_held, '|', 2));",
        "    v_role := split_part(v_held, '|', 2);",
    ),
    _one(
        "K63",
        "la clase del vigilante también para svc-risk",
        "R13",
        ASSERT_CLASS,
        "WHEN 'watchdog' THEN ARRAY['kbot_watchdog']",
        "WHEN 'watchdog' THEN ARRAY['kbot_watchdog', 'kbot_risk']",
    ),
    _one(
        "K64",
        "un evento repetido sin comparar la cuenta",
        "R2",
        EMIT,
        "            OR v_existing.paper_account_id IS DISTINCT FROM p_paper_account\n",
        "",
    ),
    _one(
        "K65",
        "un evento repetido sin comparar el mercado",
        "R2",
        EMIT,
        "            OR v_existing.market IS DISTINCT FROM p_market\n",
        "",
    ),
    _one(
        "K66",
        "un evento repetido sin comparar el símbolo",
        "R2",
        EMIT,
        "            OR v_existing.symbol IS DISTINCT FROM p_symbol\n",
        "",
    ),
    _one(
        "K67",
        "un evento repetido sin comparar la correlación",
        "R2",
        EMIT,
        "            OR v_existing.correlation_id IS DISTINCT FROM p_correlation\n",
        "",
    ),
    _one(
        "K68",
        "un evento repetido sin comparar el origen",
        "R2",
        EMIT,
        "            OR v_existing.origin IS DISTINCT FROM p_origin\n",
        "",
    ),
    _one(
        "K69",
        "un evento repetido sin comparar la marca de riesgo",
        "R2",
        EMIT,
        "            OR v_existing.is_risk IS DISTINCT FROM p_is_risk\n",
        "",
    ),
    _one(
        "K70",
        "la resolución de un evento sin tomar su fila",
        "R9",
        RESOLVE,
        " WHERE e.event_id = p_event FOR UPDATE;",
        " WHERE e.event_id = p_event;",
    ),
    _one(
        "K71",
        "la resolución de un evento en otro aislamiento",
        "R9",
        RESOLVE,
        "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
        "    IF false THEN",
    ),
    _one(
        "K72",
        "la cuenta sin parámetros que no avisa",
        "R13",
        WRITE_HALT,
        "    IF p_kind = 'parametros' AND p_raised THEN",
        "    IF false THEN",
    ),
)


# Part 2: the lives (test_intenciones_db.py)
LIFE_MUTANTS = (
    _one(
        "L01",
        "los decimales del mínimo de cantidad, sin mirar",
        "R7",
        IS_DUST,
        "    IF v_rounded = 0 OR v_rounded < p_min_base THEN",
        "    IF v_rounded = 0 THEN",
    ),
    _one(
        "L02",
        "lo que llega justo al mínimo de fondos es polvo",
        "R7",
        IS_DUST,
        "* p_bid < p_min_funds",
        "* p_bid <= p_min_funds",
    ),
    _one(
        "L03",
        "los fondos con la cantidad sin redondear",
        "R7",
        IS_DUST,
        "    RETURN v_rounded * p_bid",
        "    RETURN p_quantity * p_bid",
    ),
    _one(
        "L04",
        "el bid de un libro más antiguo que el último",
        "R7",
        LAST_BID,
        "    WHERE b.market = 'SPOT' AND",
        "    WHERE b.valid AND b.market = 'SPOT' AND",
    ),
    _one(
        "L05",
        "el bid de otra profundidad",
        "R7",
        LAST_BID,
        " AND b.depth = v_depth",
        "",
    ),
    _one(
        "L06",
        "una cobertura imposible, como si cubriera",
        "R3",
        INTENT_STATE,
        "WHEN 'imposible' THEN 'imposible'",
        "WHEN 'imposible' THEN 'cubierta'",
    ),
    _one(
        "L07",
        "una liberación que no es final",
        "R4",
        RELEASE,
        '"final":true',
        '"final":false',
    ),
    _one(
        "L08",
        "la caducidad de una reserva terminada",
        "R4",
        EXPIRE,
        "    IF EXISTS (SELECT 1 FROM trading.reservation_ends",
        "    IF false AND EXISTS (SELECT 1 FROM trading.reservation_ends",
    ),
    _one(
        "L09",
        "la caducidad de una reserva consumida",
        "R4",
        EXPIRE,
        "WHERE c.intent_id = v_reservation.intent_id",
        "WHERE false AND c.intent_id = v_reservation.intent_id",
    ),
    _one(
        "L10",
        "la caducidad antes de su hora",
        "R4",
        EXPIRE,
        "        OR v_reservation.expires_at > clock_timestamp()",
        "        OR false",
    ),
    _one(
        "L11",
        "la huella de la solicitud sin comprobar",
        "R2",
        REGISTER,
        "    IF v_text IS NULL OR v_sha256",
        "    IF v_text IS NULL OR false AND v_sha256",
    ),
    _one(
        "L12",
        "la misma clave con otra solicitud",
        "R2",
        REGISTER,
        "            OR v_existing.request_sha256 <> v_sha256\n",
        "",
    ),
    _one(
        "L13",
        "la misma clave con otro límite",
        "R2",
        REGISTER,
        "            OR v_existing.deadline IS DISTINCT FROM v_deadline\n",
        "",
    ),
    _one(
        "L14",
        "la misma clave en otra cuenta",
        "R2",
        REGISTER,
        "        IF v_existing.paper_account_id <> p_paper_account\n",
        "        IF false\n",
    ),
    _one(
        "L15",
        "cualquier intención desde el broker",
        "R10",
        REGISTER,
        "= 'broker' AND (",
        "= 'broker' AND false AND (",
    ),
    _one(
        "L16",
        "registrar con otra clase",
        "R8",
        REGISTER,
        "ARRAY['riesgo', 'broker']",
        "ARRAY['riesgo', 'broker', 'barrido']",
    ),
    _one(
        "L17",
        "una gestión de otro instrumento",
        "R7",
        REGISTER,
        "        IF NOT FOUND OR v_symbol",
        "        IF NOT FOUND OR false AND v_symbol",
    ),
    _one(
        "L18",
        "buscar en otra cuenta",
        "R2",
        FIND,
        "    IF v_existing.paper_account_id <> p_paper_account OR",
        "    IF",
    ),
    _one(
        "L19",
        "buscar con otro tipo",
        "R2",
        FIND,
        " OR v_existing.kind <> p_kind",
        "",
    ),
    _one(
        "L20",
        "buscar con otra huella",
        "R2",
        FIND,
        "        OR v_existing.request_sha256 IS DISTINCT FROM p_sha256\n",
        "",
    ),
    _one(
        "L21",
        "un rechazo de la capa con cualquier motivo",
        "R3",
        REFUSE,
        "    IF v_reason IS DISTINCT FROM p_reason OR p_reason IS NULL THEN",
        "    IF false THEN",
    ),
    _one(
        "L22",
        "un rechazo de la capa que deja el interés",
        "R3",
        REFUSE,
        "'intencion:' || p_intent, false",
        "'intencion:' || p_intent, true",
    ),
    _one(
        "L23",
        "una decisión sin su cobertura",
        "R3",
        AUTHORIZE,
        "    IF v_state <> (CASE",
        "    IF false AND v_state <> (CASE",
    ),
    _one(
        "L24",
        "una decisión después de su límite",
        "R3",
        AUTHORIZE,
        "    IF v_at > v_intent.deadline THEN",
        "    IF false THEN",
    ),
    _one(
        "L25",
        "la huella de la decisión sin comprobar",
        "R3",
        AUTHORIZE,
        "    IF v_given ->> 'record_sha256' IS",
        "    IF false AND v_given ->> 'record_sha256' IS",
    ),
    _one(
        "L26",
        "la decisión de otra intención",
        "R3",
        AUTHORIZE,
        "    IF v_record -> 'intent' IS",
        "    IF false AND v_record -> 'intent' IS",
    ),
    _one(
        "L27",
        "polvo por cualquier rechazo",
        "R3",
        AUTHORIZE,
        "        AND v_reason = 'nada_que_cerrar'\n",
        "",
    ),
    _one(
        "L28",
        "polvo sin conocer el bid",
        "R7",
        AUTHORIZE,
        "        ), false);",
        "        ), true);",
    ),
    _one(
        "L29",
        "una entrada rechazada que deja su interés",
        "R3",
        AUTHORIZE,
        "'intencion:' || v_id, false",
        "'intencion:' || v_id, true",
    ),
    _one(
        "L30",
        "el dinero sin la comisión",
        "R3",
        AUTHORIZE,
        "            * (1 + (v_sizing ->> 'fee')::numeric",
        "            * (1 + 0 * (v_sizing ->> 'fee')::numeric",
    ),
    _one(
        "L31",
        "el dinero redondeado hacia abajo",
        "R3",
        AUTHORIZE,
        "        v_cash := ceil(",
        "        v_cash := floor(",
    ),
    _one(
        "L32",
        "otra caducidad de la reserva",
        "R3",
        AUTHORIZE,
        "        IF v_expires IS DISTINCT FROM v_at",
        "        IF false AND v_expires IS DISTINCT FROM v_at",
    ),
    _one(
        "L33",
        "la reserva del ledger de otra vida",
        "R3",
        AUTHORIZE,
        "            OR v_event -> 'context' ->> 'position' IS DISTINCT FROM v_position\n",
        "",
    ),
    _one(
        "L34",
        "el resultado de otra posición",
        "R3",
        AUTHORIZE,
        "v_given -> 'result' -> 'request' ->> 'position' IS DISTINCT FROM v_position",
        "false",
    ),
    _one(
        "L35",
        "el resultado de otro mercado",
        "R3",
        AUTHORIZE,
        "            OR v_given -> 'result' -> 'request' ->> 'market' IS DISTINCT FROM",
        "            OR false AND v_given -> 'result' -> 'request' ->> 'market' IS DISTINCT FROM",
    ),
    _one(
        "L36",
        "una vida sin la retención de su alimento",
        "R3",
        AUTHORIZE,
        "        v_since := market.feed_hold_open(v_reservation, v_intent.interest_id);",
        "        v_since := v_at;",
    ),
    _one(
        "L37",
        "un stop que se aleja, autorizado",
        "R3",
        AUTHORIZE,
        "    ELSIF v_intent.kind <> 'acercar_stop' THEN",
        "    ELSIF false THEN",
    ),
    _one(
        "L38",
        "decidir con otra clase",
        "R8",
        AUTHORIZE,
        "ARRAY['riesgo']",
        "ARRAY['riesgo', 'broker']",
    ),
    _one(
        "L39",
        "un segundo consumo",
        "R4",
        CONSUME,
        "    IF FOUND THEN\n        -- F5E5A-06",
        "    IF false THEN\n        -- F5E5A-06",
    ),
    _one(
        "L40",
        "consumir lo que no es consumible",
        "R4",
        CONSUME,
        "    IF NOT FOUND OR NOT v_decision.consumable THEN",
        "    IF NOT FOUND THEN",
    ),
    _one(
        "L41",
        "el instante del bloqueo, no el de después de leer",
        "R4",
        CONSUME,
        "    v_now := clock_timestamp();",
        "    v_now := v_at;",
    ),
    _one(
        "L42",
        "consumir una reserva terminada",
        "R4",
        CONSUME,
        "            WHEN v_ended THEN 'reserva_terminada'\n",
        "",
    ),
    _one(
        "L43",
        "consumir después del límite",
        "R4",
        CONSUME,
        "            WHEN v_now > v_intent.deadline THEN 'admision_vencida'\n",
        "",
    ),
    _one(
        "L44",
        "consumir una reserva caducada",
        "R4",
        CONSUME,
        "            WHEN v_now >= v_reservation.expires_at THEN 'reserva_caducada'\n",
        "",
    ),
    _one(
        "L45",
        "un consumo vencido que no libera",
        "R4",
        CONSUME,
        "    IF v_outcome = 'vencida' AND NOT v_ended THEN",
        "    IF false THEN",
    ),
    _one(
        "L46",
        "la orden sin su latencia",
        "R4",
        CONSUME,
        "v_now + p_latency_us",
        "v_now + 0 * p_latency_us",
    ),
    _one(
        "L47",
        "un cierre de una posición cerrada",
        "R7",
        CONSUME,
        "        IF v_open = 0 THEN",
        "        IF false THEN",
    ),
    _one(
        "L48",
        "el polvo sin volver a mirar",
        "R7",
        CONSUME,
        "            IF v_dust THEN",
        "            IF true THEN",
    ),
    _one(
        "L49",
        "el polvo sin libro, como negociable",
        "R7",
        CONSUME,
        "            IF v_dust IS NULL THEN",
        "            IF false THEN",
    ),
    _one(
        "L50",
        "un stop igual al vigente",
        "R7",
        CONSUME,
        "(v_stop - v_current) <= 0",
        "(v_stop - v_current) < 0",
    ),
    _one(
        "L51",
        "un stop sin mirar la dirección",
        "R7",
        CONSUME,
        "v_position.direction * (v_stop",
        "1 * (v_stop",
    ),
    _one(
        "L52",
        "una orden en vuelo que no ocupa",
        "R5",
        EXCLUSION,
        "(c.outcome = 'consumida' OR ",
        "(",
    ),
    _one(
        "L53",
        "una entrada caducada que ocupa",
        "R5",
        EXCLUSION,
        "r.expires_at > clock_timestamp())",
        "true)",
    ),
    _one(
        "L54",
        "una entrada junto a una posición abierta",
        "R5",
        EXCLUSION,
        "    IF v_live + v_open > 1 THEN",
        "    IF v_live > 1 THEN",
    ),
    _one(
        "L55",
        "una decisión por record_evaluation",
        "R3",
        RECORD,
        "    IF p_request -> 'decision' IS NOT NULL THEN",
        "    IF false THEN",
    ),
    _one(
        "L56",
        "el efecto caducar_reserva, sin aplicar",
        "R4",
        WRITE,
        "        ELSIF v_item ->> 'kind' = 'caducar_reserva' THEN",
        "        ELSIF false THEN",
    ),
    _one(
        "L57",
        "el efecto cancelar_reservas, sin aplicar",
        "R4",
        WRITE,
        "        ELSIF v_item ->> 'kind' = 'cancelar_reservas' THEN",
        "        ELSIF false THEN",
    ),
    _one(
        "L58",
        "cancelar una orden que ya salió",
        "R4",
        WRITE,
        "WHERE c.intent_id = r.intent_id",
        "WHERE false AND c.intent_id = r.intent_id",
    ),
    Mutant(
        "L59",
        "la reserva del ledger de otra orden",
        "R3",
        function=AUTHORIZE,
        changes=(
            (
                "OR v_event -> 'context' ->> 'order' IS DISTINCT FROM v_reservation::text",
                "",
            ),
            (
                "OR trading.reserved_cash(p_paper_account, v_reservation::text) <> v_cash",
                "",
            ),
        ),
    ),
    Mutant(
        "L60",
        "la reserva del ledger por otro importe",
        "R3",
        function=AUTHORIZE,
        changes=(
            (
                "OR (v_event -> 'request' ->> 'amount')::numeric IS DISTINCT FROM v_cash",
                "",
            ),
            (
                "OR trading.reserved_cash(p_paper_account, v_reservation::text) <> v_cash",
                "",
            ),
        ),
    ),
    Mutant("L61", "dos entradas vivas", "R5", drop=("risk_reservations_exclusion",)),
    Mutant(
        "L62", "una posición junto a una entrada viva", "R5", drop=("paper_positions_exclusion",)
    ),
    Mutant("L63", "una decisión junto a un rechazo", "R3", drop=("risk_decisions_una_respuesta",)),
    Mutant("L64", "un rechazo junto a una decisión", "R3", drop=("intent_refusals_una_respuesta",)),
    Mutant("L65", "cerrar más de lo abierto", "R7", drop=("close_reservations_pendiente",)),
    Mutant("L66", "las tablas de las vidas sin su solo inserción", "R10", drop=LIFE_ROW_TRIGGERS),
    Mutant(
        "L67",
        "las tablas de las vidas sin su protección del vaciado",
        "R10",
        drop=LIFE_TRUNCATE_TRIGGERS,
    ),
    _one(
        "L68",
        "el polvo sin ningún bid (F5E5A-05)",
        "R7",
        IS_DUST,
        " OR p_bid IS NULL OR p_bid <= 0",
        "",
    ),
    _one(
        "L69",
        "un consumo repetido con otra latencia (F5E5A-06)",
        "R4",
        CONSUME,
        "        IF v_existing.latency_us <> p_latency_us THEN",
        "        IF false THEN",
    ),
    _one(
        "L70",
        "un cierre con lo autorizado en lugar de lo pendiente (F5E5A-07)",
        "R7",
        CONSUME,
        "            v_quantity := trading.pending_close(v_close);",
        "            SELECT c.quantity INTO v_quantity FROM trading.close_reservations c"
        " WHERE c.close_reservation_id = v_close;",
    ),
)
ASIENTO_MUTANTS = (
    _one(
        "A01",
        "lo conocido después de la transacción",
        "R7",
        CHECK_KNOWN,
        "    IF p_known > p_at THEN",
        "    IF false THEN",
    ),
    _one(
        "A02",
        "conocido sin esperar a que se publique",
        "R7",
        CHECK_KNOWN,
        "greatest(p_economic, v_released) + ",
        "p_economic + ",
    ),
    _one(
        "A03",
        "la evidencia en el resultado de otra posición",
        "R7",
        ADD_TO_RESULT,
        "      AND r.position_id IS NOT DISTINCT FROM p_position;",
        ";",
    ),
    _one(
        "A06",
        "se sueltan primero las reservas más antiguas",
        "R7",
        SETTLE_CLOSES,
        "ORDER BY c.seq DESC",
        "ORDER BY c.seq",
    ),
    _one(
        "A07",
        "se suelta más de lo que sobra",
        "R7",
        SETTLE_CLOSES,
        "v_part := least(v_pending, v_excess);",
        "v_part := v_pending;",
    ),
    _one(
        "A08",
        "una reserva agotada sin su final",
        "R7",
        SETTLE_CLOSES,
        "IF p_quantity = v_pending OR p_open = 0 THEN",
        "IF p_open = 0 THEN",
    ),
    _one(
        "A09",
        "un lote usa más de lo reservado",
        "R7",
        SETTLE_CLOSES,
        "        IF p_quantity > v_pending THEN",
        "        IF false THEN",
    ),
    _one(
        "A10",
        "el cruce de un stop que no está vigente",
        "R7",
        WRITE_CROSSING,
        "    IF v_in_force IS DISTINCT FROM v_stop THEN",
        "    IF false THEN",
    ),
    _one(
        "A11",
        "el cruce anterior a su stop",
        "R7",
        WRITE_CROSSING,
        "      AND s.in_force_at <= v_released;",
        ";",
    ),
    _one(
        "A12",
        "un cruce del futuro",
        "R7",
        WRITE_CROSSING,
        "    IF v_released > p_at THEN",
        "    IF false THEN",
    ),
    _one(
        "A13",
        "otra observación del mismo cruce",
        "R2",
        WRITE_CROSSING,
        "            OR v_existing.observation IS DISTINCT FROM p_crossing ->> 'observation'\n",
        "",
    ),
    _one(
        "A14",
        "el cruce de una posición cerrada",
        "R7",
        WRITE_CROSSING,
        "    IF trading.open_quantity(p_paper_account, v_position) = 0 THEN",
        "    IF false THEN",
    ),
    _one(
        "A15",
        "una vida sin su comienzo",
        "R7",
        START_LIFE,
        "    IF v_kind IS NULL OR v_kind NOT IN",
        "    IF v_kind NOT IN",
    ),
    _one(
        "A16",
        "una entrada al otro lado de su stop sin su cruce",
        "R7",
        START_LIFE,
        "    IF p_beyond <> (jsonb_typeof(p_start -> 'crossing') IS NOT DISTINCT "
        "FROM 'object') THEN",
        "    IF false THEN",
    ),
    _one(
        "A17",
        "el cruce de otra posición",
        "R7",
        START_LIFE,
        "        IF p_start -> 'crossing' ->> 'position_id' IS DISTINCT FROM p_position THEN",
        "        IF false THEN",
    ),
    _one(
        "A18",
        "la vida empieza con el cierre de otra",
        "R12",
        START_LIFE,
        "        IF v_text::jsonb ->> 'position_id' IS DISTINCT FROM p_position THEN",
        "        IF false THEN",
    ),
    _one(
        "A19",
        "el objetivo, desde la transacción",
        "R12",
        START_LIFE,
        "            p_known + v_latency * interval '1 microsecond'",
        "            p_at + v_latency * interval '1 microsecond'",
    ),
    _one(
        "A20",
        "la identidad de lo asentado con lo que crece",
        "R2",
        REQUEST_HASH,
        "(p_request - 'evidence')::text",
        "p_request::text",
    ),
    _one(
        "A21",
        "un lote que no es el de su huella",
        "R7",
        WRITE_LOT,
        "    IF p_request ->> 'lot_sha256' IS DISTINCT FROM\n"
        "        encode(sha256(convert_to(p_request ->> 'lot', 'UTF8')), 'hex')\n"
        "    THEN",
        "    IF false THEN",
    ),
    _one(
        "A22",
        "un lote antes de que actúe su orden",
        "R7",
        WRITE_LOT,
        "    IF v_economic < v_order.acts_at\n        OR (v_candle",
        "    IF (v_candle",
    ),
    _one(
        "A23",
        "una ejecución propia publicada en otro instante",
        "R7",
        WRITE_LOT,
        "    IF v_kind = 'propia' AND v_released IS DISTINCT FROM v_economic THEN",
        "    IF false THEN",
    ),
    _one(
        "A24",
        "la cronología de otra clase",
        "R7",
        WRITE_LOT,
        "THEN 'liquidacion' ELSE 'propia' END)",
        "THEN 'liquidacion' ELSE v_kind END)",
    ),
    _one(
        "A25",
        "un lote anterior al último asentado",
        "R7",
        WRITE_LOT,
        "        IF NOT trading.in_order(",
        "        IF false AND NOT trading.in_order(",
    ),
    _one(
        "A26",
        "un libro que no es el vigente",
        "R7",
        BOOK_IN_FORCE,
        " OR v_book.recibido IS DISTINCT FROM p_received\n"
        "        OR v_book.sequence IS DISTINCT FROM p_sequence\n",
        "\n",
    ),
    _one(
        "A27",
        "una ejecución propia sin su libro",
        "R7",
        WRITE_LOT,
        "    IF v_executes AND v_kind = 'propia' AND v_book_at IS NULL THEN",
        "    IF false THEN",
    ),
    _one(
        "A28",
        "el disparador de otro libro",
        "R7",
        WRITE_LOT,
        "OR (v_kind = 'propia' AND v_class <> 'entrada'",
        "OR (false",
    ),
    _one(
        "A29",
        "un objetivo por cualquier disparador",
        "R7",
        WRITE_LOT,
        "v_trigger !~ '^(op|vela):[^:]+$'",
        "false",
    ),
    _one(
        "A30",
        "polvo lo que se podía vender",
        "R7",
        WRITE_LOT,
        "            ) IS NOT TRUE\n",
        "            ) IS NULL\n",
    ),
    _one(
        "A31",
        "una orden de polvo que vende",
        "R7",
        WRITE_LOT,
        "    ELSIF v_class = 'polvo' THEN",
        "    ELSIF false THEN",
    ),
    _one(
        "A32",
        "la clave de un suceso, sin mirar",
        "R7",
        WRITE_LOT,
        "ELSE concat_ws(':', v_order_id, v_trigger, v_number) END)",
        "ELSE v_event ->> 'dedupe_key' END)",
    ),
    _one(
        "A33",
        "la hora de un suceso, sin mirar",
        "R7",
        WRITE_LOT,
        "            OR (v_event -> 'request' ->> 'at')::timestamptz IS DISTINCT FROM v_known\n",
        "",
    ),
    _one(
        "A34",
        "un suceso de otra posición",
        "R7",
        WRITE_LOT,
        "            OR v_event -> 'context' ->> 'position' IS DISTINCT FROM v_order.position_id\n",
        "",
    ),
    _one(
        "A35",
        "un suceso de otra reserva",
        "R7",
        WRITE_LOT,
        "            OR (v_class = 'entrada' AND v_event -> 'context' ->> 'order' "
        "IS DISTINCT FROM\n"
        "                v_reservation.reservation_id::text)\n",
        "",
    ),
    _one(
        "A36",
        "más de lo que pide la orden",
        "R7",
        WRITE_LOT,
        "    IF v_class IN ('entrada', 'salida') AND v_quantity > v_order.quantity THEN",
        "    IF false THEN",
    ),
    _one(
        "A37",
        "efectivo reservado tras la entrada",
        "R7",
        WRITE_LOT,
        "        IF trading.reserved_cash(p_paper_account, "
        "v_reservation.reservation_id::text) <> 0 THEN",
        "        IF false THEN",
    ),
    _one(
        "A38",
        "una entrada sin ejecución acaba como ejecutada",
        "R5",
        WRITE_LOT,
        "CASE WHEN v_executes THEN 'ejecutada' ELSE 'liberada' END",
        "'ejecutada'",
    ),
    _one(
        "A39",
        "los contratos del estado, sin mirar",
        "R7",
        WRITE_LOT,
        "            IF (v_state ->> 'contracts')::numeric IS DISTINCT FROM v_open",
        "            IF false",
    ),
    _one(
        "A40",
        "el margen del estado, sin mirar",
        "R7",
        WRITE_LOT,
        "                OR (v_state ->> 'margin')::numeric IS DISTINCT FROM "
        "trading.position_balance(\n"
        "                    p_paper_account, 'futures_margin', "
        "v_order.position_id\n"
        "                )\n",
        "",
    ),
    _one(
        "A41",
        "la cantidad de Spot, sin mirar",
        "R7",
        WRITE_LOT,
        "            IF (v_state ->> 'quantity')::numeric IS DISTINCT FROM v_open",
        "            IF false",
    ),
    _one(
        "A42",
        "nadie avisa de una posición cerrada",
        "R7",
        WRITE_LOT,
        "    IF v_status = 'cerrada' THEN",
        "    IF false THEN",
    ),
    _one(
        "A44",
        "un funding se salta otro",
        "R7",
        WRITE_FUNDING,
        "        v_position.symbol, v_last.funding_booked_through, v_time\n",
        "        v_position.symbol, v_time - interval '1 second', v_time\n",
    ),
    _one(
        "A45",
        "el funding de una posición cerrada",
        "R7",
        WRITE_FUNDING,
        " OR v_last.status IS DISTINCT FROM 'abierta'\n",
        "\n",
    ),
    _one(
        "A46",
        "otra tasa que la guardada",
        "R7",
        WRITE_FUNDING,
        " AND r.rate = (v_rate ->> 'value')::numeric",
        "",
    ),
    _one(
        "A47",
        "otro mark que el guardado",
        "R7",
        WRITE_FUNDING,
        "          AND m.value::numeric = (v_mark ->> 'value')::numeric\n",
        "",
    ),
    _one(
        "A48",
        "el funding redondeado a favor de la cuenta",
        "R7",
        WRITE_FUNDING,
        "v_amount := ceil(",
        "v_amount := floor(",
    ),
    _one(
        "A49",
        "el funding conocido solo con su tasa",
        "R7",
        WRITE_FUNDING,
        "            (v_mark ->> 'released_at')::timestamptz\n",
        "            NULL\n",
    ),
    _one(
        "A51",
        "se libera sin saber si queda algo sin cota",
        "R11",
        RELEASE_LIFE,
        "v_evidence::jsonb ->> 'sin_cota' IS DISTINCT FROM 'false'",
        "v_evidence::jsonb ->> 'sin_cota' = 'true'",
    ),
    _one(
        "A52",
        "se libera un resultado que falla",
        "R11",
        RELEASE_LIFE,
        "v_f1 = 'falla' OR v_evidence",
        "v_evidence",
    ),
    _one(
        "A53",
        "se libera con la clasificación de otra revisión",
        "R11",
        RELEASE_LIFE,
        " AND c.revision = v_revision",
        "",
    ),
    _one(
        "A54",
        "se libera con la posición abierta",
        "R11",
        RELEASE_LIFE,
        " OR trading.open_quantity(p_paper_account, v_reservation.position_id) > 0 THEN",
        " THEN",
    ),
    _one(
        "A55",
        "una evaluación del puente anterior a otra",
        "R12",
        BRIDGE,
        " OR v_evaluated <= v_last",
        "",
    ),
    _one(
        "A56",
        "una evaluación del puente del futuro",
        "R12",
        BRIDGE,
        " OR v_evaluated > v_at",
        "",
    ),
    _one(
        "A57",
        "un objetivo que nace en una evaluación",
        "R12",
        BRIDGE,
        "        IF v_kind = 'objetivo' THEN",
        "        IF false THEN",
    ),
    _one(
        "A58",
        "un efecto con la clave de otro",
        "R12",
        BRIDGE,
        "        IF v_view ->> 'intent_id' IS DISTINCT FROM v_key",
        "        IF false",
    ),
    _one(
        "A59",
        "un efecto con la clase de otro",
        "R12",
        BRIDGE,
        "            OR v_view ->> 'kind' IS DISTINCT FROM v_kind\n",
        "",
    ),
    _one(
        "A60",
        "los efectos al revés",
        "R12",
        BRIDGE,
        "(p_request -> 'effects') WITH ORDINALITY AS t (value, n)\n        ORDER BY t.n\n",
        "(p_request -> 'effects') WITH ORDINALITY AS t (value, n)\n        ORDER BY t.n DESC\n",
    ),
    _one(
        "A61",
        "un efecto guardado con otra petición",
        "R12",
        BRIDGE,
        "            IF v_recorded IS DISTINCT FROM v_effect ->> 'request_sha256' THEN",
        "            IF false THEN",
    ),
    _one(
        "A62",
        "un manifiesto que no es el de su huella",
        "R12",
        BRIDGE,
        "        WHERE t.value ->> 'manifest_sha256' IS DISTINCT FROM",
        "        WHERE false AND t.value ->> 'manifest_sha256' IS DISTINCT FROM",
    ),
    _one(
        "A63",
        "unas comisiones del futuro",
        "R7",
        FEES,
        " OR v_received > clock_timestamp()\n",
        "\n",
    ),
    _one(
        "A64",
        "un efecto antes que el anterior de su vida",
        "R12",
        CONSUME,
        " AND b.seq < e.seq",
        " AND false",
    ),
    _one(
        "A65",
        "el riesgo asienta lotes",
        "R8",
        SETTLE,
        "ARRAY['broker']",
        "ARRAY['broker', 'riesgo']",
    ),
    _one(
        "A66",
        "el broker escribe el puente",
        "R8",
        BRIDGE,
        "ARRAY['riesgo']",
        "ARRAY['riesgo', 'broker']",
    ),
    Mutant(
        "A67", "una posición cerrada con cierres vivos", "R7", drop=("position_states_pendiente",)
    ),
    Mutant("A68", "una posición sin stop", "R7", drop=("paper_positions_stop",)),
    Mutant("A69", "consumir tras el final", "R5", drop=("consumptions_viva",)),
    Mutant("A70", "liberar una vida con algo vivo", "R11", drop=("life_releases_sin_vida",)),
    Mutant("A71", "las tablas del asiento sin su solo inserción", "R10", drop=BOOKING_ROW_TRIGGERS),
    Mutant(
        "A72",
        "las tablas del asiento sin su protección del vaciado",
        "R10",
        drop=BOOKING_TRUNCATE_TRIGGERS,
    ),
    _one(
        "A73",
        "el nocional del estado, sin mirar",
        "R7",
        WRITE_LOT,
        "                OR abs(v_error) > v_total * greatest(v_before, 1) * "
        "0.000000000000000001\n",
        "",
    ),
    _one(
        "A74",
        "el nocional del estado, sin el redondeo de cada cierre",
        "R7",
        WRITE_LOT,
        "v_total * greatest(v_before, 1) * 0.000000000000000001",
        "0",
    ),
    _one(
        "A75",
        "un estado sin su nocional",
        "R7",
        WRITE_LOT,
        "                OR sign(v_notional) IS DISTINCT FROM sign(v_open)\n",
        "",
    ),
    _one(
        "A76",
        "el valor de apertura del estado, sin mirar",
        "R7",
        WRITE_LOT,
        "                OR (v_state ->> 'opening_value')::numeric IS DISTINCT FROM v_notional\n",
        "",
    ),
    _one(
        "A77",
        "el nocional de una entrada, sin su multiplicador",
        "R7",
        WRITE_LOT,
        "            * (v_event -> 'request' ->> 'multiplier')::numeric, 0\n",
        "            , 0\n",
    ),
    _one(
        "A78",
        "una posición con una tabla de tramos vacía",
        "R7",
        WRITE_LOT,
        "                OR coalesce(jsonb_array_length(v_tiers -> 'tiers'), 0) = 0\n",
        "",
    ),
    _one(
        "A79",
        "una posición con una tabla de tramos sin identificador",
        "R7",
        WRITE_LOT,
        "                coalesce(v_tiers ->> 'table_id', '') = ''\n                OR ",
        "                ",
    ),
    _one(
        "A80",
        "un cruce con una latencia negativa",
        "R7",
        WRITE_CROSSING,
        " OR v_latency < 0 THEN",
        " THEN",
    ),
    _one(
        "A81",
        "un cruce sin latencia",
        "R7",
        WRITE_CROSSING,
        "    IF v_latency IS NULL OR ",
        "    IF ",
    ),
    _one(
        "A82",
        "otra latencia del mismo cruce",
        "R2",
        WRITE_CROSSING,
        "            OR v_given IS DISTINCT FROM v_latency\n",
        "",
    ),
    _one(
        "A83",
        "otra liberación del mismo cruce",
        "R2",
        WRITE_CROSSING,
        "            OR v_existing.released_at IS DISTINCT FROM v_released\n",
        "",
    ),
    _one(
        "A84",
        "otro instante del mismo cruce",
        "R2",
        WRITE_CROSSING,
        "        IF v_existing.triggered_at IS DISTINCT FROM v_triggered\n            OR ",
        "        IF ",
    ),
    Mutant(
        "A85",
        "la identidad de un par de comisiones, sin mirar",
        "R2",
        FEES,
        (
            ("SELECT p.market, p.symbol, p.identity\n", "SELECT p.market, p.symbol\n"),
            (
                "SELECT t.value ->> 'market', t.value ->> 'symbol', t.value ->> 'identity'\n",
                "SELECT t.value ->> 'market', t.value ->> 'symbol'\n",
            ),
        ),
    ),
    _one(
        "A86",
        "unas comisiones con más pares",
        "R2",
        FEES,
        " OR v_recorded <> jsonb_array_length(v_pairs) OR EXISTS (",
        " OR EXISTS (",
    ),
    _one(
        "A87",
        "unas comisiones sin pares",
        "R7",
        FEES,
        " OR jsonb_array_length(v_pairs) = 0\n",
        "\n",
    ),
    _one(
        "A88",
        "liberar una vida cuya evidencia nombra otras componentes",
        "R11",
        RELEASE_LIFE,
        "\n        OR NOT trading.names_components("
        "p_paper_account, v_reservation.position_id, v_evidence)\n",
        "\n",
    ),
    _one(
        "A89",
        "una liquidación por cualquier marca",
        "R7",
        WRITE_LOT,
        "        OR (v_kind = 'liquidacion' AND v_trigger <> 'mark:' || to_char(\n"
        '            v_economic, \'YYYYMMDD"T"HH24MISSUS"Z"\'\n'
        "        ))\n",
        "",
    ),
    # the interest of a pending signal (§7.3.3)
    _one(
        "A90",
        "una señal pendiente cuyo instrumento no se alimenta",
        "R11",
        BRIDGE,
        "            SELECT 1 FROM trading.bridge_signal_states b\n"
        "            WHERE b.paper_account_id = p_paper_account AND b.signal_id = v_signal\n"
        "              AND NOT b.terminal\n        ) THEN",
        "            SELECT 1 FROM trading.bridge_signal_states b\n"
        "            WHERE b.paper_account_id = p_paper_account AND b.signal_id = v_signal\n"
        "              AND NOT b.terminal\n        ) AND NOT v_pending THEN",
    ),
    _one(
        "A91",
        "una señal terminada que se sigue alimentando",
        "R11",
        BRIDGE,
        "                v_pending\n            );",
        "                true\n            );",
    ),
    _one(
        "A92",
        "el fin de una señal que nunca esperó baja un interés",
        "R11",
        BRIDGE,
        "              AND NOT b.terminal\n        ) THEN",
        "        ) THEN",
    ),
    _one(
        "A93",
        "una señal que vuelve a esperar después de su fin",
        "R12",
        BRIDGE,
        "b.signal_id = v_signal AND b.terminal\n        ) THEN",
        "b.signal_id = v_signal AND b.terminal AND false\n        ) THEN",
    ),
)
RULE_MUTANTS = (
    _one(
        "B01",
        "qué compite, sin ensanchar el primero",
        "R7",
        COMPETE,
        "p_earlier + p_delta_us * interval '1 microsecond'",
        "p_earlier",
    ),
    _one(
        "B02",
        "qué compite, sin ensanchar el segundo",
        "R7",
        COMPETE,
        "p_later - p_delta_us * interval '1 microsecond'",
        "p_later",
    ),
    _one("B03", "dentro de un minuto se sabe el orden", "R7", COMPETE, ">=", ">"),
    _one(
        "B09",
        "solo se esperan los cobros que ya tienen su tasa",
        "R7",
        INSTANTS,
        "WHERE s.due > greatest(",
        "WHERE false AND s.due > greatest(",
    ),
    _one(
        "B10",
        "un cobro guardado que nadie anunció",
        "R7",
        INSTANTS,
        "          AND r.funding_time > p_after AND r.funding_time <= p_until\n",
        "          AND false\n",
    ),
    _one(
        "B11",
        "un anuncio adelantado borra el cobro que llega",
        "R7",
        INSTANTS,
        "                    + interval '1 minute' AS ends_at",
        "                    AS ends_at",
    ),
    _one(
        "B12",
        "un anuncio, sin lo que hay antes de lo que nombra",
        "R7",
        INSTANTS,
        " OR s.due <= a.observed_at + interval '1 minute')",
        ")",
    ),
    _one(
        "B13",
        "un anuncio, con todo lo que hay antes de lo que nombra",
        "R7",
        INSTANTS,
        "s.due >= a.following OR s.due <= a.observed_at + interval '1 minute'",
        "true",
    ),
    _one(
        "B14",
        "un anuncio vale aunque haya otro después",
        "R7",
        INSTANTS,
        "s.due <= coalesce(a.ends_at, p_until)",
        "s.due <= p_until",
    ),
    _one(
        "B15",
        "un anuncio habla de lo anterior a su lectura",
        "R7",
        INSTANTS,
        "greatest(p_after, a.observed_at)",
        "p_after",
    ),
    _one(
        "B16",
        "el anuncio que aún vale en el instante de partida, sin mirar",
        "R7",
        INSTANTS,
        "        max(r.observed_at) FILTER "
        "(WHERE r.observed_at <= p_after - interval '1 minute'),\n"
        "        min(r.observed_at)\n",
        "        max(r.observed_at)\n",
    ),
    _one(
        "B17",
        "sin anuncios no hay funding",
        "R7",
        INSTANTS,
        "    IF v_shortest IS NULL OR v_shortest < 60000 THEN",
        "    IF v_shortest < 60000 THEN",
    ),
    _one(
        "B18",
        "un anuncio sin el tiempo entre cobros",
        "R7",
        INSTANTS,
        "min(coalesce(r.granularity_ms, 0))",
        "min(r.granularity_ms)",
    ),
    _one(
        "B19",
        "el calendario de un contrato que ya no se anuncia",
        "R7",
        INSTANTS,
        "r.funding_time >= p_after - interval '2 days' AND r.observed_at <= p_after;",
        "r.observed_at <= p_after;",
    ),
    _one(
        "B20",
        "el último libro bueno, aunque haya otro después",
        "R7",
        BOOK_IN_FORCE,
        "    WHERE b.market = p_market AND b.symbol = p_symbol AND b.depth = v_depth\n",
        "    WHERE b.valid AND b.market = p_market AND b.symbol = p_symbol AND b.depth = v_depth\n",
    ),
    _one(
        "B21",
        "un libro que no superó sus comprobaciones",
        "R7",
        BOOK_IN_FORCE,
        "    IF NOT FOUND OR NOT v_book.valid OR ",
        "    IF NOT FOUND OR ",
    ),
    _one(
        "B22",
        "otra recepción con la misma secuencia",
        "R7",
        BOOK_IN_FORCE,
        " OR v_book.recibido IS DISTINCT FROM p_received\n",
        "\n",
    ),
    _one(
        "B23",
        "otro libro del mismo instante",
        "R7",
        BOOK_IN_FORCE,
        "\n        OR v_book.sequence IS DISTINCT FROM p_sequence\n",
        "\n",
    ),
    _one(
        "B24",
        "de dos libros a la vez, el primero",
        "R7",
        BOOK_IN_FORCE,
        "b.recibido DESC, b.orden DESC",
        "b.recibido DESC, b.orden",
    ),
    _one(
        "B25",
        "siempre el canal de 50 niveles",
        "R7",
        BOOK_IN_FORCE,
        "CASE WHEN bool_or(c.l50) THEN 50 ELSE 5 END",
        "50",
    ),
    _one(
        "B26",
        "un libro anterior a su cobertura",
        "R7",
        BOOK_IN_FORCE,
        " AND b.recibido >= v_since\n",
        "\n",
    ),
    _one(
        "B27",
        "la cobertura de otra vida",
        "R7",
        BOOK_IN_FORCE,
        "      AND (c.interest_id = p_interest OR (\n          p_interest IS NULL AND ",
        "      AND (c.interest_id = p_interest OR (\n          ",
    ),
    _one(
        "B28",
        "el polvo, con una cobertura cerrada",
        "R7",
        BOOK_IN_FORCE,
        "e.kind = 'cerrada' AND e.hasta <= p_at",
        "false",
    ),
    _one(
        "B29",
        "el polvo, con una cobertura que aún no empieza",
        "R7",
        BOOK_IN_FORCE,
        "c.desde <= p_at AND NOT EXISTS (",
        "NOT EXISTS (",
    ),
    _one(
        "B30",
        "un libro cuando falta alimento por escribir",
        "R7",
        BOOK_IN_FORCE,
        "WHERE l.hasta > p_at)",
        "WHERE l.hasta >= p_at)",
    ),
    _one(
        "B31",
        "un corte que aún no se conoce",
        "R7",
        BOOK_IN_FORCE,
        " AND d.recibido <= p_at AND ",
        " AND ",
    ),
    _one(
        "B32",
        "un corte anterior al libro",
        "R7",
        BOOK_IN_FORCE,
        " AND d.started_at >= v_book.recibido\n",
        "\n",
    ),
    _one(
        "B33",
        "un corte de otro mercado",
        "R7",
        BOOK_IN_FORCE,
        "        WHERE d.market = p_market AND ",
        "        WHERE ",
    ),
    _one(
        "B34",
        "un intervalo perdido, sin mirar",
        "R7",
        BOOK_IN_FORCE,
        "        WHERE l.lost_to <= p_at AND ",
        "        WHERE false AND l.lost_to <= p_at AND ",
    ),
    _one(
        "B35",
        "un intervalo perdido que aún no se conoce",
        "R7",
        BOOK_IN_FORCE,
        "        WHERE l.lost_to <= p_at AND ",
        "        WHERE ",
    ),
    _one(
        "B36",
        "un intervalo perdido antes del libro",
        "R7",
        BOOK_IN_FORCE,
        " AND l.lost_from >= v_book.recibido\n",
        "\n",
    ),
    _one(
        "B37",
        "la prueba de vida de otro mercado",
        "R7",
        BOOK_IN_FORCE,
        "        WHERE f.market = p_market AND ",
        "        WHERE ",
    ),
    _one(
        "B38",
        "una prueba de vida anterior a V",
        "R7",
        BOOK_IN_FORCE,
        " AND f.recibido >= v_lives AND ",
        " AND ",
    ),
    _one(
        "B39",
        "una prueba de vida posterior",
        "R7",
        BOOK_IN_FORCE,
        " AND f.recibido <= p_at\n",
        "\n",
    ),
    _one(
        "B40",
        "el libro vigente al recibirse, no al ejecutar",
        "R7",
        WRITE_LOT,
        "            v_market, v_symbol, v_interest, v_economic, v_silence, v_book_at,\n",
        "            v_market, v_symbol, v_interest, v_book_at, v_silence, v_book_at,\n",
    ),
    _one(
        "B41",
        "una ejecución liberada antes de ocurrir",
        "R7",
        WRITE_LOT,
        "ELSE v_economic END\n    ) IS NOT TRUE THEN",
        "ELSE v_released END\n    ) IS NOT TRUE THEN",
    ),
    _one(
        "B42",
        "una vela liberada antes de acabar",
        "R7",
        WRITE_LOT,
        "        THEN date_trunc('minute', v_economic) + interval '1 minute' ELSE",
        "        THEN v_economic ELSE",
    ),
    _one(
        "B43",
        "la vela del minuto en que se activa la orden",
        "R7",
        WRITE_LOT,
        "        OR (v_candle AND date_trunc('minute', v_economic) < v_order.acts_at)\n",
        "",
    ),
    _one(
        "B44",
        "una vela con el nombre de otra",
        "R7",
        WRITE_LOT,
        "        OR (v_candle AND v_trigger <> ",
        "        OR (false AND v_trigger <> ",
    ),
)
COMPONENT_MUTANTS = (
    _one(
        "D01",
        "una componente de un solo suceso",
        "R7",
        IS_BRANCH,
        "    IF (cardinality(p_instants) > 1) IS NOT TRUE THEN",
        "    IF cardinality(p_instants) IS NULL THEN",
    ),
    _one(
        "D02",
        "una rama que cambia un orden que dan los minutos",
        "R7",
        IS_BRANCH,
        "\n            OR trading.compete(b.instant, a.instant, p_delta_us) IS NOT TRUE\n",
        "\n",
    ),
    _one(
        "D03",
        "una rama que cambia el orden causal",
        "R7",
        IS_BRANCH,
        "            b.chain = a.chain\n            OR ",
        "            ",
    ),
    _one(
        "D04",
        "dos sucesos de una cadena, como si compitieran",
        "R7",
        IS_BRANCH,
        "((b.chain = a.chain) IS NOT TRUE AND trading.compete(",
        "(trading.compete(",
    ),
    _one(
        "D05",
        "sucesos que nada une",
        "R7",
        IS_BRANCH,
        "    RETURN cardinality(v_joined) = cardinality(p_instants);",
        "    RETURN true;",
    ),
    _one(
        "D06",
        "un lote de otra componente no cuenta en el orden",
        "R7",
        IN_ORDER,
        "e.component_id = p_component AND e.order_id = l.order_id",
        "e.order_id = l.order_id",
    ),
    _one(
        "D07",
        "un funding de otra componente no cuenta en el orden",
        "R7",
        IN_ORDER,
        "e.component_id = p_component AND e.funding_time = f.funding_time",
        "e.funding_time = f.funding_time",
    ),
    _one(
        "D08",
        "un lote no va detrás de otro posterior de su rama",
        "R7",
        IN_ORDER,
        "e.component_id = p_component AND e.order_id = l.order_id",
        "false",
    ),
    _one(
        "D09",
        "un lote no va detrás de un funding posterior de su rama",
        "R7",
        IN_ORDER,
        "e.component_id = p_component AND e.funding_time = f.funding_time",
        "false",
    ),
    _one(
        "D10",
        "una componente conocida con el primero de sus sucesos",
        "R7",
        CHECK_KNOWN,
        "SELECT max(e.released_at), max(c.confirmation_us)",
        "SELECT min(e.released_at), max(c.confirmation_us)",
    ),
    _one(
        "D11",
        "un suceso con otra confirmación que su componente",
        "R7",
        CHECK_KNOWN,
        " OR p_confirmation_us <> v_confirmation\n",
        "\n",
    ),
    _one(
        "D12",
        "cada suceso de una componente, conocido por su cuenta",
        "R7",
        CHECK_KNOWN,
        "    IF p_component IS NOT NULL THEN",
        "    IF false THEN",
    ),
    _one(
        "D13",
        "una componente asentada por piezas",
        "R7",
        ADD_TO_RESULT,
        "    IF p_position IS NOT NULL AND NOT trading.names_components(",
        "    IF false AND NOT trading.names_components(",
    ),
    _one(
        "D14",
        "las componentes de otra posición en la evidencia",
        "R7",
        NAMES,
        " AND c.position_id = p_position;",
        ";",
    ),
    _one(
        "D15",
        "un lote ya asentado por su cuenta, sin decirlo",
        "R2",
        WRITE_LOT,
        "    IF EXISTS (\n"
        "        SELECT 1 FROM trading.lots l WHERE l.order_id = v_order_id AND l.trigger = "
        "v_trigger\n"
        "    ) THEN",
        "    IF false THEN",
    ),
    _one(
        "D16",
        "un lote de otra posición",
        "R7",
        WRITE_LOT,
        "    IF p_component IS NOT NULL AND v_order.position_id IS DISTINCT FROM (",
        "    IF false AND v_order.position_id IS DISTINCT FROM (",
    ),
    _one(
        "D17",
        "un cobro pendiente, escondido con otro nombre",
        "R7",
        WRITE_LOT,
        "\n                  AND e.outcome IN ('funding', 'funding_sin_efecto')\n",
        "\n",
    ),
    _one(
        "D18",
        "un cobro pendiente que asienta otra componente",
        "R7",
        WRITE_LOT,
        "e.component_id = p_component AND e.economic_at = d.due",
        "e.economic_at = d.due",
    ),
    _one(
        "D19",
        "un lote no deja detrás un cobro de su rama",
        "R7",
        WRITE_LOT,
        "e.component_id = p_component AND e.economic_at = d.due",
        "false",
    ),
    _one(
        "D20",
        "un funding detrás de un lote de otra componente",
        "R7",
        WRITE_FUNDING,
        "e.component_id = p_component AND e.order_id = l.order_id",
        "e.order_id = l.order_id",
    ),
    _one(
        "D21",
        "un funding no va detrás de un lote posterior de su rama",
        "R7",
        WRITE_FUNDING,
        "e.component_id = p_component AND e.order_id = l.order_id",
        "false",
    ),
    _one(
        "D22",
        "otra petición de la misma componente",
        "R2",
        COMPONENT,
        "        IF v_booked.request_sha256 <> v_sha256 THEN",
        "        IF false THEN",
    ),
    _one(
        "D23",
        "una componente repetida, sin buscarla",
        "R2",
        COMPONENT,
        "    IF FOUND THEN\n        IF v_booked",
        "    IF false THEN\n        IF v_booked",
    ),
    _one(
        "D24",
        "el nombre de una componente, en el orden de su rama",
        "R7",
        COMPONENT,
        " ORDER BY (t.value ->> 'name') COLLATE \"C\")",
        ")",
    ),
    _one(
        "D25",
        "una rama que el simulador no tiene",
        "R7",
        COMPONENT,
        "    IF trading.is_branch(v_instants, v_chains, v_delta) IS NOT TRUE THEN",
        "    IF false THEN",
    ),
    _one(
        "D26",
        "los cobros sin efecto, sin su orden",
        "R7",
        COMPONENT,
        "            WHEN e.outcome IN ('funding', 'funding_sin_efecto') THEN 'funding'\n",
        "            WHEN e.outcome = 'funding' THEN 'funding'\n",
    ),
    _one(
        "D27",
        "los lotes de una orden, sin su orden",
        "R7",
        COMPONENT,
        "            ELSE e.order_id::text\n",
        "            ELSE NULL\n",
    ),
    _one(
        "D28",
        "una componente que no asienta nada",
        "R7",
        COMPONENT,
        "    IF v_any IS NOT TRUE THEN",
        "    IF false THEN",
    ),
    _one(
        "D29",
        "un funding de otra posición",
        "R7",
        COMPONENT,
        "            IF v_event.request ->> 'position_id' IS DISTINCT FROM v_position THEN",
        "            IF false THEN",
    ),
    _one(
        "D30",
        "un cobro sin efecto con la posición abierta",
        "R7",
        CHECK_EVENT,
        "        WHEN v_class = 'funding' AND v_open > 0 THEN 'funding'\n",
        "        WHEN v_class = 'funding' AND v_open > 0 THEN v_event.outcome\n",
    ),
    _one(
        "D31",
        "un cobro sin efecto que nadie esperaba",
        "R7",
        CHECK_EVENT,
        "        IF v_open > 0 OR v_event.economic_at = ANY (",
        "        IF v_open >= 0 OR v_event.economic_at = ANY (",
    ),
    _one(
        "D32",
        "un suceso sin efecto, conocido cuando ocurre",
        "R7",
        COMPONENT,
        "            ELSE (s.event ->> 'released_at')::timestamptz\n",
        "            ELSE (s.event ->> 'economic_at')::timestamptz\n",
    ),
    _one(
        "D33",
        "el funding de una componente, conocido con su tasa",
        "R7",
        COMPONENT,
        "                (s.request -> 'mark' ->> 'released_at')::timestamptz\n",
        "                NULL\n",
    ),
    _one(
        "D34",
        "los eventos de una componente, sin su resultado",
        "R7",
        COMPONENT,
        "trading.add_to_result(p_paper_account, v_position, v_ids, p_request -> 'evidence')",
        "trading.add_to_result(p_paper_account, v_position, '{}', p_request -> 'evidence')",
    ),
    _one(
        "D36",
        "la respuesta de una componente, en otro orden",
        "R2",
        COMPONENT_VIEW,
        "        END ORDER BY e.place\n",
        "        END ORDER BY e.name\n",
    ),
    # and what the commit refuses
    Mutant("D37", "una componente a la que le falta un lote", "R7", keys=("trading.lots",)),
    Mutant(
        "D38",
        "una componente a la que le falta un funding",
        "R7",
        keys=("trading.funding_bookings",),
    ),
    _one(
        "D39",
        "un lote anterior a otro lote",
        "R7",
        IN_ORDER,
        "o.position_id = p_position\n",
        "o.position_id = p_position AND false\n",
    ),
    _one(
        "D40",
        "un lote anterior a un funding",
        "R7",
        IN_ORDER,
        "f.position_id = p_position\n",
        "f.position_id = p_position AND false\n",
    ),
    _one(
        "D41",
        "un lote en el mismo instante que otro",
        "R7",
        IN_ORDER,
        "l.economic_at > p_economic",
        "l.economic_at >= p_economic",
    ),
)
# what each event of a component is, and what it leaves (F5E5A-15)
_DUE_UNTIL = "        max(e.released_at)\n"
_OUTCOME = "        WHEN v_class = 'funding' AND v_open > 0 THEN 'funding'\n"
_EXECUTIONS = "'^(funding|mark|cancelacion):'"
EVENT_MUTANTS = (
    Mutant(
        "E01",
        "un funding con el desenlace genérico",
        "R7",
        CHECK_EVENT,
        (
            (
                _OUTCOME,
                "        WHEN v_class = 'funding' AND v_event.outcome = 'sin_efecto'"
                " THEN 'sin_efecto'\n" + _OUTCOME,
            ),
        ),
        keys=("component_events_clase",),
    ),
    Mutant("E02", "un funding con el nombre de su marca", "R7", keys=("component_events_clase",)),
    Mutant("E03", "un suceso de dos componentes", "R7", keys=("component_events_una_vez",)),
    # the T_k that compete with an execution
    _one(
        "E04",
        "un cobro que compite, fuera de la componente",
        "R7",
        COMPONENT,
        "        IF v_left IS NOT NULL THEN",
        "        IF false THEN",
    ),
    _one(
        "E05",
        "los cobros que vencen antes que el último suceso",
        "R7",
        COMPONENT,
        _DUE_UNTIL,
        "        max(e.economic_at)\n",
    ),
    _one(
        "E06",
        "los cobros que vencen antes de la confirmación",
        "R7",
        COMPONENT,
        _DUE_UNTIL,
        "        max(e.released_at) + (p_request ->> 'confirmation_us')::int8"
        " * interval '1 microsecond'\n",
    ),
    _one(
        "E07",
        "los cobros ya asentados, otra vez pendientes",
        "R7",
        COMPONENT,
        "        ORDER BY s.seq DESC\n",
        "        ORDER BY s.seq\n",
    ),
    _one(
        "E08",
        "una marca, como si fuera una ejecución",
        "R7",
        COMPONENT,
        _EXECUTIONS,
        "'^(funding|cancelacion):'",
    ),
    _one(
        "E09",
        "una cancelación, como si fuera una ejecución",
        "R7",
        COMPONENT,
        _EXECUTIONS,
        "'^(funding|mark):'",
    ),
    _one(
        "E10",
        "un funding, como si fuera una ejecución",
        "R7",
        COMPONENT,
        _EXECUTIONS,
        "'^(mark|cancelacion):'",
    ),
    _one(
        "E11",
        "los cobros que van detrás de las ejecuciones",
        "R7",
        COMPONENT,
        "\n              AND trading.compete(e.economic_at, d.due, v_delta)\n",
        "\n",
    ),
    _one(
        "E12",
        "los cobros que compiten sin delta",
        "R7",
        COMPONENT,
        "trading.compete(e.economic_at, d.due, v_delta)",
        "trading.compete(e.economic_at, d.due, 0)",
    ),
    _one(
        "E13",
        "un cobro, escondido con otro nombre",
        "R7",
        COMPONENT,
        " AND e.economic_at = d.due AND e.name LIKE 'funding:%'\n",
        " AND e.economic_at = d.due\n",
    ),
    _one(
        "E14",
        "un cobro, por otro que sí está",
        "R7",
        COMPONENT,
        " AND e.economic_at = d.due AND e.name LIKE 'funding:%'\n",
        " AND e.name LIKE 'funding:%'\n",
    ),
    _one(
        "E15",
        "un cobro de 0, que nada cambia",
        "R7",
        COMPONENT,
        " AND r.rate = 0\n",
        " AND false\n",
    ),
    _one(
        "E16",
        "cualquier cobro liquidado, como si fuera de 0",
        "R7",
        COMPONENT,
        " AND r.rate = 0\n",
        "\n",
    ),
    _one(
        "E17",
        "un cobro anunciado como 0",
        "R7",
        COMPONENT,
        " AND r.kind = 'liquidado'\n",
        "\n",
    ),
    _one(
        "E18",
        "el cobro de 0 de otro contrato",
        "R7",
        COMPONENT,
        " AND r.symbol = v_symbol AND r.kind",
        " AND r.kind",
    ),
    _one(
        "E19",
        "el cobro de 0 de otro instante",
        "R7",
        COMPONENT,
        "              AND r.funding_time = d.due AND r.rate",
        "              AND r.rate",
    ),
    # each event, against what the base has
    _one(
        "E20",
        "los sucesos de una componente, sin mirar",
        "R7",
        COMPONENT,
        "        v_done := trading.check_component_event(v_id, v_event.place);\n",
        "",
    ),
    _one(
        "E21",
        "un suceso que la base no tiene",
        "R7",
        CHECK_EVENT,
        "    IF v_name IS DISTINCT FROM v_event.name THEN",
        "    IF v_name <> v_event.name THEN",
    ),
    _one(
        "E22",
        "un suceso con el nombre de otro",
        "R7",
        CHECK_EVENT,
        "    IF v_name IS DISTINCT FROM v_event.name THEN",
        "    IF v_name IS NULL THEN",
    ),
    _one(
        "E23",
        "un cobro ya asentado, sin efecto",
        "R7",
        CHECK_EVENT,
        "        ORDER BY s.seq DESC\n",
        "        ORDER BY s.seq\n",
    ),
    _one(
        "E24",
        "una marca de otro contrato",
        "R7",
        CHECK_EVENT,
        "        WHERE m.symbol = v_position.symbol AND m.recibido",
        "        WHERE m.recibido",
    ),
    _one(
        "E25",
        "una marca antes de llegar",
        "R7",
        CHECK_EVENT,
        " AND m.recibido <= v_event.released_at\n",
        "\n",
    ),
    _one(
        "E26",
        "una marca de casi su instante",
        "R7",
        CHECK_EVENT,
        " AND div(v_ms, 1) = v_ms\n",
        "\n",
    ),
    _one(
        "E27",
        "cualquier lote, con el nombre de una marca",
        "R7",
        CHECK_EVENT,
        "coalesce(v_event.trigger, 'mark:' || v_stamp)",
        "'mark:' || v_stamp",
    ),
    _one(
        "E28",
        "la cancelación de otra posición",
        "R7",
        CHECK_EVENT,
        "          AND o.position_id = v_event.position_id AND o.class IN ('stop', 'salida', "
        "'polvo')\n          AND o.acts_at = v_event.economic_at",
        "          AND o.class IN ('stop', 'salida', 'polvo')\n"
        "          AND o.acts_at = v_event.economic_at",
    ),
    _one(
        "E29",
        "una cancelación por cualquier orden",
        "R7",
        CHECK_EVENT,
        " AND o.class IN ('stop', 'salida', 'polvo')\n"
        "          AND o.acts_at = v_event.economic_at",
        "\n          AND o.acts_at = v_event.economic_at",
    ),
    _one(
        "E30",
        "una cancelación en otro instante",
        "R7",
        CHECK_EVENT,
        "          AND o.acts_at = v_event.economic_at AND v_event.released_at",
        "          AND v_event.released_at",
    ),
    _one(
        "E31",
        "una cancelación conocida después",
        "R7",
        CHECK_EVENT,
        "          AND o.acts_at = v_event.economic_at AND v_event.released_at = "
        "v_event.economic_at\n",
        "          AND o.acts_at = v_event.economic_at\n",
    ),
    _one(
        "E32",
        "el lote de otra orden, como un cruce del objetivo",
        "R7",
        CHECK_EVENT,
        "            WHEN v_event.order_id = v_target.order_id THEN v_event.trigger\n",
        "            ELSE v_event.trigger\n",
    ),
    _one(
        "E33",
        "un cruce por la vela de las marcas",
        "R7",
        CHECK_EVENT,
        "            WHERE c.series = 'last' AND c.market",
        "            WHERE c.market",
    ),
    _one(
        "E34",
        "un cruce por la vela de otro contrato",
        "R7",
        CHECK_EVENT,
        "\n              AND c.symbol = v_position.symbol AND c.recorded_at",
        "\n              AND c.recorded_at",
    ),
    _one(
        "E35",
        "un cruce por una vela antes de llegar",
        "R7",
        CHECK_EVENT,
        " AND c.recorded_at <= v_event.released_at\n",
        "\n",
    ),
    _one(
        "E36",
        "un cruce por una vela en otro instante",
        "R7",
        CHECK_EVENT,
        "              AND c.open_time = v_event.economic_at - interval '30 seconds'\n",
        "              AND c.open_time = date_trunc('minute', v_event.economic_at)\n",
    ),
    _one(
        "E37",
        "un cruce por la vela en que se puso el objetivo",
        "R7",
        CHECK_EVENT,
        "              AND c.open_time >= v_target.acts_at;\n",
        "              AND v_event.economic_at >= v_target.acts_at;\n",
    ),
    _one(
        "E38",
        "un cruce por una operación de otro mercado",
        "R7",
        CHECK_EVENT,
        "            WHERE t.market = v_position.market AND t.symbol",
        "            WHERE t.symbol",
    ),
    _one(
        "E39",
        "un cruce por una operación de otro contrato",
        "R7",
        CHECK_EVENT,
        " AND t.symbol = v_position.symbol\n",
        "\n",
    ),
    _one(
        "E40",
        "un cruce por una operación antes de llegar",
        "R7",
        CHECK_EVENT,
        "              AND t.recibido <= v_event.released_at\n",
        "",
    ),
    _one(
        "E41",
        "un cruce por una operación en otro instante",
        "R7",
        CHECK_EVENT,
        "              AND div(t.kucoin_time::numeric, 1000)\n"
        "                  = extract(epoch FROM v_event.economic_at) * 1000000\n",
        "",
    ),
    _one(
        "E42",
        "un cruce por una operación anterior al objetivo",
        "R7",
        CHECK_EVENT,
        "              AND v_event.economic_at >= v_target.acts_at\n",
        "",
    ),
    _one(
        "E43",
        "el mismo intento de una orden, otra vez",
        "R7",
        CHECK_EVENT,
        "            SELECT count(*) FROM trading.lots l WHERE l.order_id = o.order_id\n",
        "            SELECT 0\n",
    ),
    _one(
        "E44",
        "un intento de la orden de otra posición",
        "R7",
        CHECK_EVENT,
        "          AND o.position_id = v_event.position_id AND o.class IN ('stop', 'salida', "
        "'polvo')\n          AND v_class",
        "          AND o.class IN ('stop', 'salida', 'polvo')\n          AND v_class",
    ),
    _one(
        "E45",
        "un intento del stop, con el nombre de su orden",
        "R7",
        CHECK_EVENT,
        "CASE o.class WHEN 'stop' THEN 'stop' ELSE o.order_id::text END",
        "o.order_id::text",
    ),
    _one(
        "E46",
        "un intento, con el nombre de otra orden",
        "R7",
        CHECK_EVENT,
        "          AND o.order_id = coalesce(v_event.order_id, o.order_id)\n",
        "",
    ),
    _one(
        "E47",
        "un intento antes de que actúe su orden",
        "R7",
        CHECK_EVENT,
        "          AND o.acts_at <= v_event.economic_at AND v_event.released_at",
        "          AND v_event.released_at",
    ),
    _one(
        "E48",
        "un intento conocido después",
        "R7",
        CHECK_EVENT,
        "          AND o.acts_at <= v_event.economic_at AND v_event.released_at = "
        "v_event.economic_at\n",
        "          AND o.acts_at <= v_event.economic_at\n",
    ),
    # and what each one leaves
    _one(
        "E49",
        "un cruce sin nada abierto, como un lote",
        "R7",
        CHECK_EVENT,
        "        WHEN v_open = 0 OR v_class = 'cancelacion' THEN 'sin_efecto'\n",
        "        WHEN v_class = 'cancelacion' THEN 'sin_efecto'\n",
    ),
    _one(
        "E50",
        "una cancelación, como un lote",
        "R7",
        CHECK_EVENT,
        "        WHEN v_open = 0 OR v_class = 'cancelacion' THEN 'sin_efecto'\n",
        "        WHEN v_open = 0 THEN 'sin_efecto'\n",
    ),
    _one(
        "E51",
        "una marca, siempre como un lote",
        "R7",
        CHECK_EVENT,
        "        WHEN v_class = 'mark' THEN v_event.outcome\n",
        "",
    ),
    _one(
        "E52",
        "un lote, escondido como un suceso sin efecto",
        "R7",
        CHECK_EVENT,
        "        ELSE 'lote'\n",
        "        ELSE v_event.outcome\n",
    ),
    _one(
        "E53",
        "el objetivo vende lo que no es negociable",
        "R7",
        CHECK_EVENT,
        "        IF trading.is_dust(\n",
        "        IF false AND trading.is_dust(\n",
    ),
    _one(
        "E54",
        "lo negociable, con los datos de después",
        "R7",
        CHECK_EVENT,
        "          AND m.observed_at <= v_event.economic_at\n",
        "",
    ),
    _one(
        "E55",
        "el objetivo vende después de cancelarse en su rama",
        "R7",
        CHECK_EVENT,
        " AND e.place < p_place\n              AND e.name",
        " AND false\n              AND e.name",
    ),
    _one(
        "E56",
        "el objetivo no vende antes de cancelarse en su rama",
        "R7",
        CHECK_EVENT,
        " AND e.place < p_place\n              AND e.name",
        "\n              AND e.name",
    ),
    _one(
        "E57",
        "la orden de otra posición cancela el objetivo",
        "R7",
        CHECK_EVENT,
        "              AND o.position_id = v_event.position_id AND o.class IN ('stop', 'salida', "
        "'polvo')\n              AND NOT",
        "              AND o.class IN ('stop', 'salida', 'polvo')\n              AND NOT",
    ),
    _one(
        "E58",
        "una cancelación que compite, como si fuera anterior",
        "R7",
        CHECK_EVENT,
        "NOT trading.compete(o.acts_at, v_event.economic_at, v_delta)",
        "o.acts_at < v_event.economic_at",
    ),
    _one(
        "E59",
        "el objetivo vende después de cancelarse",
        "R7",
        CHECK_EVENT,
        "NOT trading.compete(o.acts_at, v_event.economic_at, v_delta)",
        "false",
    ),
    _one(
        "E60",
        "la liquidación, fuera de las ejecuciones por su nombre",
        "R7",
        COMPONENT,
        "(e.outcome = 'lote' OR e.name !~ '^(funding|mark|cancelacion):')",
        "e.name !~ '^(funding|mark|cancelacion):'",
    ),
    _one(
        "E61",
        "los intentos sin efecto no cuentan",
        "R7",
        CHECK_EVENT,
        "AND e.outcome = 'sin_efecto'\n        )) INTO v_name",
        "AND false\n        )) INTO v_name",
    ),
    _one(
        "E62",
        "cuentan también los intentos con su lote, dos veces",
        "R7",
        CHECK_EVENT,
        "              AND split_part(e.name, ':', 1) = v_class AND e.outcome = 'sin_efecto'\n",
        "              AND split_part(e.name, ':', 1) = v_class\n",
    ),
    _one(
        "E63",
        "cuentan los sucesos sin efecto que no son intentos",
        "R7",
        CHECK_EVENT,
        "              AND split_part(e.name, ':', 1) = v_class AND e.outcome = 'sin_efecto'\n",
        "              AND e.outcome = 'sin_efecto'\n",
    ),
    _one(
        "E64",
        "una rama que rompe el orden causal de una decisión",
        "R7",
        COMPONENT,
        "    IF trading.breaks_cause(v_id) THEN",
        "    IF false THEN",
    ),
    _one(
        "E65",
        "la cancelación, detrás de un intento posterior",
        "R7",
        BREAKS_CAUSE,
        "b.name LIKE 'cancelacion:%' AND b.economic_at < a.economic_at",
        "false",
    ),
    _one(
        "E66",
        "lo que ya se sabía justo al decidir, detrás",
        "R7",
        BREAKS_CAUSE,
        "b.released_at <= a.economic_at",
        "b.released_at < a.economic_at",
    ),
    _one(
        "E67",
        "la decisión, en el instante de lo que hace",
        "R7",
        BREAKS_CAUSE,
        " - o.latency_us * interval '1 microsecond'",
        "",
    ),
    _one(
        "E68",
        "una cancelación no mira lo que ya se sabía",
        "R7",
        BREAKS_CAUSE,
        "WHEN 'cancelacion' THEN o.acts_at = a.economic_at",
        "WHEN 'cancelacion' THEN false",
    ),
    _one(
        "E69",
        "un intento no mira lo que ya se sabía",
        "R7",
        BREAKS_CAUSE,
        "ELSE o.order_id::text = split_part(a.name, ':', 1)",
        "ELSE false",
    ),
    _one(
        "E70",
        "un T_k con efecto puede ir detrás de quien ya lo sabía",
        "R7",
        BREAKS_CAUSE,
        "(b.name ~ '^(mark|objetivo):' OR b.outcome = 'funding')",
        "b.name ~ '^(mark|objetivo):'",
    ),
    _one(
        "E71",
        "un T_k sin efecto, por su liberación",
        "R7",
        BREAKS_CAUSE,
        "(b.name ~ '^(mark|objetivo):' OR b.outcome = 'funding')",
        "b.name ~ '^(mark|objetivo|funding):'",
    ),
    _one(
        "E72",
        "un mark puede ir detrás de quien ya lo sabía",
        "R7",
        BREAKS_CAUSE,
        "'^(mark|objetivo):'",
        "'^objetivo:'",
    ),
    _one(
        "E73",
        "un cruce puede ir detrás de quien ya lo sabía",
        "R7",
        BREAKS_CAUSE,
        "'^(mark|objetivo):'",
        "'^mark:'",
    ),
)
# F5-E6a: the 0010, and what the 0009 does with it
PROCESS_MUTANTS = (
    Mutant(
        "Y01",
        "dos copias de un servicio",
        "PR2",
        BEGIN_SESSION,
        (("pg_try_advisory_lock(", "pg_try_advisory_lock_shared("),),
        only="a_session_is",
    ),
    Mutant(
        "Y02",
        "la sesión de otra conexión",
        "PR2",
        ASSERT_SESSION,
        (("\n      AND s.connection = v_connection;", ";"),),
        only="a_session_is",
    ),
    Mutant(
        "Y03",
        "la sesión de una conexión que acabó, con su número de proceso",
        "PR2",
        ASSERT_SESSION,
        (("s.connection = v_connection", "s.backend_pid = pg_backend_pid()"),),
        only="a_session_is",
    ),
    Mutant(
        "Y127",
        "el último número que se dio, y no el de esta conexión",
        "PR2",
        THIS_CONNECTION,
        (
            (
                "RETURN currval('ops.sessions_connection_seq');",
                "RETURN (SELECT last_value FROM ops.sessions_connection_seq);",
            ),
        ),
        only="a_session_is",
    ),
    Mutant(
        "Y04",
        "la sesión de otra cuenta",
        "PR2",
        ASSERT_SESSION,
        ((" AND s.paper_account_id = p_paper_account\n", "\n"),),
        only="a_session_is",
    ),
    Mutant(
        "Y05",
        "una sesión que empieza antes que las evaluaciones",
        "PR2",
        BEGIN_SESSION,
        (("SELECT max(e.seq)", "SELECT min(e.seq)"),),
        only="a_session_is",
    ),
    Mutant(
        "Y06",
        "una sesión que empieza tras su propio latido",
        "PR11",
        BEGIN_SESSION,
        (("h.service = 'svc-watchdog'", "h.service = v_service"),),
        only="the_beats",
    ),
    Mutant(
        "Y07",
        "una sesión del bróker con la cuenta al día",
        "PR4",
        BEGIN_SESSION,
        (("v_done := trading.open_round(p_paper_account, 'sesion');", "v_done := true;"),),
        only="a_session_of_the_broker",
    ),
    Mutant(
        "Y08",
        "una cuenta sin ninguna ronda, al día",
        "PR4",
        IS_HALF,
        (("), true);", "), false);"),),
        only="a_session_of_the_broker",
    ),
    Mutant(
        "Y09",
        "una fila de más por asiento",
        "PR4",
        OPEN_ROUND,
        (("    IF v_half THEN\n", "    IF false THEN\n"),),
        only="whatever_is_booked",
    ),
    Mutant(
        "Y10",
        "los latidos empiezan de nuevo",
        "PR11",
        BEAT,
        (("number = h.number + 1", "number = 1"),),
        only="the_beats",
    ),
    Mutant(
        "Y11",
        "un latido sin su hora",
        "PR11",
        BEAT,
        (("beat_at = clock_timestamp(), ", ""),),
        only="the_beats",
    ),
    Mutant(
        "Y12",
        "un latido de todos los servicios",
        "PR11",
        BEAT,
        ((" AND h.service = v_service;\n    IF NOT FOUND", ";\n    IF NOT FOUND"),),
        only="the_beats",
    ),
    Mutant(
        "Y13",
        "un arranque escrito cada vez",
        "PR2",
        STARTUP,
        (("v_last.ready IS NOT DISTINCT FROM p_ready AND v_last.checks = p_checks", "false"),),
        only="a_start",
    ),
    Mutant(
        "Y14",
        "un arranque completo que se rehace",
        "PR2",
        STARTUP,
        (("    IF v_last.ready THEN\n", "    IF false THEN\n"),),
        only="a_start",
    ),
    Mutant(
        "Y15",
        "un lote que no deja la cuenta a medias",
        "PR4",
        AFTER_BOOKING,
        (("v_done := trading.open_round(NEW.paper_account_id, 'lote');", "v_done := true;"),),
        only="whatever_is_booked",
    ),
    Mutant(
        "Y16",
        "un asiento que no la deja a medias",
        "PR4",
        AFTER_BOOKING,
        (("v_done := trading.open_round(NEW.paper_account_id, 'evento');", "v_done := true;"),),
        only="whatever_is_booked",
    ),
    Mutant(
        "Y17",
        "la reserva de una entrada la deja a medias",
        "PR4",
        AFTER_BOOKING,
        (("ELSIF NEW.kind NOT IN ('reserva', 'liberacion') THEN", "ELSE"),),
        only="whatever_is_booked",
    ),
    Mutant(
        "Y18",
        "un paso al día después de un asiento",
        "PR4",
        AFTER_BOOKING,
        (("    SET settled = false\n", "    SET settled = true\n"),),
        only="whatever_is_booked or a_round_is_whole",
    ),
    Mutant(
        "Y19",
        "un paso que vuelve a un lote anterior",
        "PR3",
        STEP,
        (("    IF p_batch < v_last.batch_id THEN\n", "    IF false THEN\n"),),
        only="never_goes_back",
    ),
    Mutant(
        "Y20",
        "un paso más allá de su lote",
        "PR3",
        STEP,
        (("v_until > v_end OR ", ""),),
        only="never_goes_back",
    ),
    Mutant(
        "Y21",
        "un paso que retrocede",
        "PR3",
        STEP,
        ((" OR v_until < v_last.processed_until\n", "\n"),),
        only="never_goes_back",
    ),
    Mutant(
        "Y22",
        "un paso que olvida hasta dónde llegó",
        "PR3",
        STEP,
        (("\n        OR (v_until IS NULL AND v_last.processed_until IS NOT NULL)", ""),),
        only="never_goes_back",
    ),
    Mutant(
        "Y23",
        "un paso agotado que mueve la marca",
        "PR3",
        STEP,
        (("CASE WHEN p_exhausted THEN v_last.processed_until ELSE p_until END", "p_until"),),
        only="never_goes_back",
    ),
    Mutant(
        "Y24",
        "un paso que no pone la vida al día",
        "PR4",
        STEP,
        (("settled = true, worst_known", "worst_known"),),
        only="whatever_is_booked or a_round_is_whole",
    ),
    Mutant(
        "Y25",
        "un paso agotado que no se dice",
        "PR4",
        STEP,
        (("exhausted = p_exhausted,", "exhausted = false,"),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y26",
        "un paso de una vida ya suelta",
        "PR4",
        STEP,
        (
            (
                "\n"
                "      AND NOT EXISTS (\n"
                "          SELECT 1 FROM trading.life_releases l WHERE l.reservation_id ="
                " r.reservation_id\n"
                "      );",
                ";",
            ),
        ),
        only="a_released_life",
    ),
    Mutant(
        "Y27",
        "un paso de la vida de otra cuenta",
        "PR3",
        STEP,
        ((" AND r.paper_account_id = p_paper_account\n", "\n"),),
        only="never_goes_back",
    ),
    Mutant(
        "Y28",
        "un paso de una entrada sin consumir",
        "PR3",
        STEP,
        (("    JOIN trading.consumptions", "    LEFT JOIN trading.consumptions"),),
        only="never_goes_back",
    ),
    Mutant(
        "Y29",
        "un cruce en la misma marca, a tiempo",
        "PR12",
        LATE,
        (("(p_crossed <= v_watermark)", "(p_crossed < v_watermark)"),),
        only="behind_the_watermark or compared_with",
    ),
    Mutant(
        "Y30",
        "un cruce tardío sin su parada",
        "PR12",
        LATE,
        (("'cruce_tardio', true,", "'cruce_tardio', false,"),),
        only="behind_the_watermark or compared_with",
    ),
    Mutant(
        "Y31",
        "la parada, solo hasta el descubrimiento",
        "PR12",
        LATE,
        (("v_target := p_at + v_tau * interval '1 second';", "v_target := p_at;"),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y32",
        "un intervalo sin protección que no hubo",
        "PR12",
        LATE,
        (("v_since := p_crossed + v_tau * interval '1 second';", "v_since := p_crossed;"),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y33",
        "sin las entradas autorizadas en el intervalo",
        "PR12",
        LATE,
        (("e.evaluated_at BETWEEN v_since AND p_at OR ", ""),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y34",
        "sin las entradas consumidas en el intervalo",
        "PR12",
        LATE,
        ((" OR c.consumed_at BETWEEN v_since AND p_at", ""),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y35",
        "la marca, más allá de una vida",
        "PR3",
        SUPERVISE,
        (("    WHERE t.until < p_until\n", "    WHERE false\n"),),
        only="never_beyond or a_round_is_whole",
    ),
    Mutant(
        "Y36",
        "la marca, más allá de una entrada sin su paso",
        "PR3",
        SUPERVISE,
        (("greatest(s.processed_until, c.consumed_at)", "s.processed_until"),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y37",
        "la marca no mira las órdenes sin su lote",
        "PR3",
        SUPERVISE,
        (
            (
                "            NOT EXISTS (\n"
                "                SELECT 1 FROM trading.reservation_ends e\n"
                "                WHERE e.reservation_id = r.reservation_id\n"
                "            ) OR (",
                "            (",
            ),
        ),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y38",
        "la marca no mira las posiciones abiertas",
        "PR3",
        SUPERVISE,
        ((") = 'abierta'\n", ") = 'ninguna'\n"),),
        only="never_beyond or a_round_is_whole",
    ),
    Mutant(
        "Y39",
        "una vida cerrada que detiene la marca",
        "PR4",
        SUPERVISE,
        ((") = 'abierta'\n", ") IS NOT NULL\n"),),
        only="a_released_life",
    ),
    Mutant(
        "Y40",
        "la marca, más allá de su lote",
        "PR3",
        SUPERVISE,
        ((" OR p_until > v_end THEN", " THEN"),),
        only="never_beyond",
    ),
    Mutant(
        "Y41",
        "la marca, hasta ningún instante",
        "PR3",
        SUPERVISE,
        ((" OR p_until IS NULL OR", " OR"),),
        only="never_beyond",
    ),
    Mutant(
        "Y42",
        "la parada por un cruce tardío se quita antes",
        "PR12",
        SUPERVISE,
        (("    IF p_until >= (\n", "    IF p_until IS DISTINCT FROM (\n"),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y43",
        "la parada, hasta el primer objetivo",
        "PR12",
        SUPERVISE,
        (("SELECT max(l.target_at)", "SELECT min(l.target_at)"),),
        only="behind_the_watermark",
    ),
    Mutant(
        "Y44",
        "una ronda con vidas en lotes distintos",
        "PR4",
        SUPERVISE,
        (("s.batch_id <> p_batch OR ", ""),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y45",
        "una ronda con un paso agotado",
        "PR4",
        SUPERVISE,
        (("s.exhausted OR ", ""),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y46",
        "una ronda con un asiento posterior a su paso",
        "PR4",
        SUPERVISE,
        ((" OR NOT s.settled\n", "\n"),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y47",
        "una vida suelta que no deja cerrar la ronda",
        "PR4",
        SUPERVISE,
        (
            (
                "\n"
                "          AND NOT EXISTS (\n"
                "              SELECT 1 FROM trading.life_releases l WHERE l.reservation_id ="
                " r.reservation_id\n"
                "          )",
                "",
            ),
        ),
        only="a_released_life",
    ),
    Mutant(
        "Y48",
        "una vida nacida tras el lote no deja cerrarla",
        "PR4",
        SUPERVISE,
        (("ELSE c.consumed_at < v_end OR EXISTS (", "ELSE true OR EXISTS ("),),
        only="a_round_is_whole or born_after",
    ),
    Mutant(
        "Y49",
        "una vida sin su paso, al día",
        "PR4",
        SUPERVISE,
        (("ELSE c.consumed_at < v_end OR EXISTS (", "ELSE EXISTS ("),),
        only="a_round_is_whole",
    ),
    Mutant(
        "Y50",
        "una vida nacida tras el lote y ya asentada, al día",
        "PR4",
        SUPERVISE,
        (
            (
                "ELSE c.consumed_at < v_end OR EXISTS (",
                "ELSE c.consumed_at < v_end OR false AND EXISTS (",
            ),
        ),
        only="born_after",
    ),
    Mutant(
        "Y51",
        "una fila de más por ronda",
        "PR4",
        SUPERVISE,
        (("        IF v_half IS DISTINCT FROM false THEN\n", "        IF true THEN\n"),),
        only="whatever_is_booked",
    ),
    Mutant(
        "Y52",
        "una entrada de antes de la sesión, consumida",
        "PR2",
        CONSUME,
        (("            WHEN v_before THEN 'sesion_anterior'\n", ""),),
        only="before_the_session",
    ),
    Mutant(
        "Y53",
        "la última evaluación antes de la sesión, posterior",
        "PR2",
        CONSUME,
        (("e.seq <= s.after_evaluation", "e.seq < s.after_evaluation"),),
        only="before_the_session",
    ),
    Mutant(
        "Y54",
        "una entrada consumida con la parada puesta",
        "PR7",
        CONSUME,
        (("            WHEN v_halted THEN 'parada'\n", ""),),
        only="a_halt_stops",
    ),
    Mutant(
        "Y55",
        "la parada del watchdog no detiene lo autorizado",
        "PR7",
        CONSUME,
        (("f.kind IN ('watchdog', ", "f.kind IN ("),),
        only="a_halt_stops",
    ),
    Mutant(
        "Y56",
        "la pausa del propietario no detiene lo autorizado",
        "PR7",
        CONSUME,
        (
            (
                ", 'pausa_propietario')\n              AND NOT EXISTS (",
                ")\n              AND NOT EXISTS (",
            ),
        ),
        only="a_halt_stops",
    ),
    Mutant(
        "Y57",
        "el cruce tardío no detiene lo autorizado",
        "PR7",
        CONSUME,
        (("'watchdog', 'cruce_tardio', ", "'watchdog', "),),
        only="a_halt_stops",
    ),
    Mutant(
        "Y58",
        "una parada quitada que sigue",
        "PR7",
        CONSUME,
        (
            (
                "                    AND g.seq > f.seq\n",
                "                    AND g.seq > f.seq AND false\n",
            ),
        ),
        only="a_halt_stops",
    ),
    Mutant(
        "Y59",
        "el cruce de un stop no mira la marca",
        "PR12",
        WRITE_CROSSING,
        (
            (
                "    v_late := trading.late_crossing(\n"
                "        p_paper_account, p_at, v_position, 'stop:' || v_stop, v_triggered\n"
                "    );\n",
                "",
            ),
        ),
        only="compared_with",
    ),
    Mutant(
        "Y60",
        "el cruce de un objetivo no mira la marca",
        "PR12",
        WRITE_LOT,
        (("IF v_kind IN ('limitada', 'liquidacion') THEN", "IF v_kind IN ('liquidacion') THEN"),),
        only="compared_with",
    ),
    Mutant(
        "Y61",
        "una liquidación no mira la marca",
        "PR12",
        WRITE_LOT,
        (("IF v_kind IN ('limitada', 'liquidacion') THEN", "IF v_kind IN ('limitada') THEN"),),
        only="compared_with",
    ),
    Mutant(
        "Y62",
        "una salida propia, como un cruce",
        "PR12",
        WRITE_LOT,
        (
            (
                "IF v_kind IN ('limitada', 'liquidacion') THEN",
                "IF v_kind IN ('limitada', 'liquidacion', 'propia') THEN",
            ),
        ),
        only="compared_with",
    ),
    Mutant(
        "Y63",
        "una acción sobre la valoración con la cuenta a medias",
        "PR4",
        WRITE,
        (
            (
                "\n"
                "      AND (a.kind NOT IN ('reiniciar_pico', 'reanudar_tras_dd')\n"
                "          OR NOT trading.is_half_settled(p_paper_account))",
                "",
            ),
        ),
        only="between_two",
    ),
    Mutant(
        "Y64",
        "se cambian las filas de los procesos",
        "PR2",
        drop=PROCESS_ROW_TRIGGERS,
        only="not_rewritten",
    ),
    Mutant(
        "Y65",
        "se vacían las tablas de los procesos",
        "PR2",
        drop=PROCESS_TRUNCATE_TRIGGERS,
        only="not_rewritten",
    ),
    Mutant(
        "Y66",
        "la marca vuelve atrás",
        "PR3",
        WATERMARK,
        (("    IF p_until < v_until THEN", "    IF false THEN"),),
        only="never_beyond",
    ),
    Mutant(
        "Y67",
        "la marca se escribe aunque no avance",
        "PR3",
        WATERMARK,
        (("    IF p_until > v_until OR v_until IS NULL THEN", "    IF true THEN"),),
        only="never_beyond",
    ),
    Mutant(
        "Y68",
        "una alerta que cambia de texto, un conflicto",
        "PR10",
        ALERT,
        (
            (
                "    IF EXISTS (SELECT 1 FROM ops.events e WHERE e.dedupe_key = v_key) THEN\n"
                "        RETURN false;\n    END IF;\n",
                "",
            ),
        ),
        only="told_once",
    ),
    Mutant(
        "Y69",
        "una alerta para todos los servicios",
        "PR10",
        ALERT,
        (("'proceso:' || v_service || ':' ||", "'proceso:' ||"),),
        only="told_once",
    ),
    Mutant(
        "Y70",
        "una alerta para todas las cuentas",
        "PR10",
        ALERT,
        (("|| p_paper_account || ':' || p_key", "|| p_key"),),
        only="told_once",
    ),
)
ACTION_MUTANTS = (
    # §7.7.7: what waits, how it is repeated, where it goes, and what the watchdog says
    Mutant(
        "Y71",
        "una actuación en conflicto también espera a svc-risk",
        "PR5",
        APPLIED,
        ((") = 'aplicada'", ") IN ('aplicada', 'en_conflicto')"),),
        only="could_see_and_did_not",
    ),
    Mutant(
        "Y72",
        "de dos actuaciones, primero la última",
        "PR5",
        APPLIED,
        (("    ORDER BY a.seq\n", "    ORDER BY a.seq DESC\n"),),
        only="two_actions",
    ),
    Mutant(
        "Y73",
        "la actuación de otra cuenta detiene a esta",
        "PR5",
        APPLIED,
        (("    WHERE a.paper_account_id = p_paper_account\n      AND (", "    WHERE ("),),
        only="another_account",
    ),
    Mutant(
        "Y74",
        "una decisión integra la actuación",
        "PR5",
        REPEATED,
        (("p_kind <> 'evaluar' OR ", ""),),
        only="only_admits",
    ),
    Mutant(
        "Y75",
        "integrada con acciones del propietario",
        "PR5",
        REPEATED,
        (("p_request -> 'actions' <> '[]'::jsonb", "false"),),
        only="only_admits",
    ),
    Mutant(
        "Y76",
        "integrada con un cambio de conjunto",
        "PR5",
        REPEATED,
        (("nullif(p_request -> 'parameter_set', 'null') IS NOT NULL", "false"),),
        only="only_admits",
    ),
    Mutant(
        "Y77",
        "integrada desde otro estado",
        "PR5",
        REPEATED,
        (("p_request ->> 'base_seq' IS DISTINCT FROM v_given ->> 'estado_base'", "false"),),
        only="only_admits",
    ),
    Mutant(
        "Y78",
        "integrada con otra foto",
        "PR5",
        REPEATED,
        (("p_request ->> 'snapshot' IS DISTINCT FROM v_action.snapshot", "false"),),
        only="only_admits",
    ),
    Mutant(
        "Y79",
        "integrada con otro conjunto",
        "PR5",
        REPEATED,
        (
            (
                "p_request ->> 'parameters_sha256'"
                " IS DISTINCT FROM v_given ->> 'parametros_sha256'",
                "false",
            ),
        ),
        only="only_admits",
    ),
    Mutant(
        "Y80",
        "integrada con otros límites",
        "PR5",
        REPEATED,
        (("p_request ->> 'limits_sha256' IS DISTINCT FROM v_given ->> 'limites_sha256'", "false"),),
        only="only_admits",
    ),
    Mutant(
        "Y81",
        "integrada con otra F4",
        "PR5",
        REPEATED,
        (
            (
                "(p_request ->> 'record')::jsonb -> 'capa' ->> 'f4'\n"
                "            IS DISTINCT FROM v_given ->> 'f4_sha256'",
                "false",
            ),
        ),
        only="only_admits",
    ),
    Mutant(
        "Y82",
        "integrada con otro resultado",
        "PR5",
        REPEATED,
        (
            (
                "p_request -> 'state' ->> 'sha256' IS DISTINCT FROM v_given ->> 'estado_sha256'",
                "false",
            ),
        ),
        only="only_admits",
    ),
    Mutant(
        "Y83",
        "integrada en el instante de ahora",
        "PR5",
        REPEATED,
        (("    RETURN v_action.seen_at;", "    RETURN clock_timestamp();"),),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y84",
        "una actuación aplicada, resuelta sin conflicto",
        "PR5",
        MOVE,
        (("('aplicada', 'integrada'), ", "('aplicada', 'integrada'), ('aplicada', 'resuelta'), "),),
        only="the_states",
    ),
    Mutant(
        "Y85",
        "una actuación terminada vuelve a empezar",
        "PR5",
        MOVE,
        (
            (
                "('aplicada', 'integrada'), ",
                "('aplicada', 'integrada'), ('integrada', 'en_conflicto'), ",
            ),
        ),
        only="the_states",
    ),
    Mutant(
        "Y86",
        "la parada se va con la primera que termina",
        "PR6",
        MOVE,
        (
            (
                "        WHERE a.paper_account_id = v_account\n",
                "        WHERE false AND a.paper_account_id = v_account\n",
            ),
        ),
        only="until_every_action_ends",
    ),
    Mutant(
        "Y87",
        "un conflicto ya no sostiene su parada",
        "PR6",
        MOVE,
        (
            (
                "s.state IN ('superada', 'integrada', 'resuelta')",
                "s.state IN ('superada', 'integrada', 'resuelta', 'en_conflicto')",
            ),
        ),
        only="until_every_action_ends",
    ),
    Mutant(
        "Y88",
        "la parada sigue tras resolver",
        "PR5",
        MOVE,
        (("p_state IN ('integrada', 'resuelta') AND", "p_state = 'integrada' AND"),),
        only="could_see_and_did_not",
    ),
    Mutant(
        "Y89",
        "la parada sigue tras integrar",
        "PR5",
        MOVE,
        (("p_state IN ('integrada', 'resuelta') AND", "p_state = 'resuelta' AND"),),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y90",
        "la parada espera a las actuaciones de otra cuenta",
        "PR5",
        MOVE,
        (("a.paper_account_id = v_account", "true"),),
        only="another_account",
    ),
    Mutant(
        "Y91",
        "lo que la F4 ya retiró, por no visto",
        "PR6",
        UNSEEN,
        (("(e.evaluated_at >= p_seen OR s.seq = (", "(s.seq = ("),),
        only="already_took_away",
    ),
    Mutant(
        "Y92",
        "el estado en vigor no cuenta",
        "PR6",
        UNSEEN,
        (("OR s.seq = (", "OR s.seq < 0 AND s.seq = ("),),
        only="had_ended",
    ),
    Mutant(
        "Y93",
        "vista por la evaluación de otra cuenta",
        "PR6",
        UNSEEN,
        (("WHERE e.paper_account_id = p_paper_account\n", "WHERE true\n"),),
        only="another_account",
    ),
    Mutant(
        "Y94",
        "un límite diario de ayer vale para hoy",
        "PR6",
        UNSEEN,
        (("timestamptz > p_seen", "timestamptz IS NOT NULL"),),
        only="had_ended",
    ),
    Mutant(
        "Y95",
        "la caída máxima nunca está vista",
        "PR6",
        UNSEEN,
        (("s.state::jsonb ->> 'halt_dd_since' IS NOT NULL", "false"),),
        only="its_place",
    ),
    Mutant(
        "Y96",
        "la caída máxima vista en la parada general",
        "PR6",
        UNSEEN,
        (("'halt_dd_since'", "'general_stop_since'"),),
        only="its_place",
    ),
    Mutant(
        "Y97",
        "la parada general nunca está vista",
        "PR6",
        UNSEEN,
        (("s.state::jsonb ->> 'general_stop_since' IS NOT NULL", "false"),),
        only="already_took_away",
    ),
    Mutant(
        "Y98",
        "actúa un watchdog sin sesión",
        "PR2",
        ACT,
        (("ops.assert_session(p_paper_account, 'svc-watchdog')", "'x'"),),
        only="only_the_session",
    ),
    Mutant(
        "Y99",
        "la misma actuación, otra vez",
        "PR5",
        ACT,
        (("    IF FOUND THEN\n        IF v_kept", "    IF false THEN\n        IF v_kept"),),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y100",
        "la petición de otra cuenta",
        "PR5",
        ACT,
        (("(v_given ->> 'cuenta')::int8 IS DISTINCT FROM p_paper_account", "false"),),
        only="says_all",
    ),
    Mutant(
        "Y101",
        "sin decir la parada",
        "PR5",
        ACT,
        (("v_breaches IS NULL\n            OR ", ""),),
        only="says_all",
    ),
    Mutant(
        "Y102",
        "con una parada que no es de la F4",
        "PR5",
        ACT,
        (("NOT v_breaches <@ ARRAY['limite_diario', 'halt_dd', 'parada_general']", "false"),),
        only="says_all",
    ),
    Mutant(
        "Y103",
        "sin decir cuándo la vio",
        "PR5",
        ACT,
        (("v_seen IS NULL OR ", ""),),
        only="says_all",
    ),
    Mutant(
        "Y104",
        "vista en el futuro",
        "PR5",
        ACT,
        ((" OR v_seen > v_at", ""),),
        only="says_all",
    ),
    Mutant(
        "Y105",
        "con otra foto que la que dice",
        "PR5",
        ACT,
        (
            (
                "v_given ->> 'foto_sha256' IS DISTINCT FROM\n"
                "                encode(sha256(convert_to(p_snapshot, 'UTF8')), 'hex')",
                "false",
            ),
        ),
        only="says_all",
    ),
    Mutant(
        "Y106",
        "sin lo que hace falta para repetirla",
        "PR5",
        ACT,
        (("'f4_sha256') > 0", "'f4_sha256') > 1"),),
        only="says_all",
    ),
    Mutant(
        "Y107",
        "sin decir qué pudo perderse",
        "PR5",
        ACT,
        (("coalesce(v_given ->> 'origen', '') = ''", "false"),),
        only="says_all",
    ),
    Mutant(
        "Y108",
        "aplicada desde un estado con otro contenido",
        "PR6",
        ACT,
        (("\n        AND v_last.state_sha256 = v_given ->> 'estado_base_sha256'", ""),),
        only="says_all",
    ),
    Mutant(
        "Y109",
        "aplicada desde un estado que no es el último",
        "PR6",
        ACT,
        (("v_last.seq = (v_given ->> 'estado_base')::int4\n        AND ", ""),),
        only="says_all",
    ),
    Mutant(
        "Y110",
        "una infracción que la F4 ya vio, en conflicto",
        "PR6",
        ACT,
        (("v_seen) = '{}'", "v_seen) IS NULL"),),
        only="sees_too",
    ),
    Mutant(
        "Y111",
        "un conflicto sin parada",
        "PR6",
        ACT,
        (("IF v_state <> 'superada' THEN", "IF v_state = 'aplicada' THEN"),),
        only="until_every_action_ends",
    ),
    Mutant(
        "Y112",
        "una actuación aplicada sin parada",
        "PR5",
        ACT,
        (("IF v_state <> 'superada' THEN", "IF v_state = 'en_conflicto' THEN"),),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y113",
        "una parada por lo que la F4 ya vio",
        "PR6",
        ACT,
        (("IF v_state <> 'superada' THEN", "IF true THEN"),),
        only="sees_too",
    ),
    Mutant(
        "Y114",
        "la alerta de una actuación, a otra cola",
        "PR5",
        ACT,
        (("'alerta', 'alertas'", "'alerta', 'nadie'"),),
        only="taken_once",
    ),
    Mutant(
        "Y115",
        "un conflicto de una que no espera",
        "PR5",
        CONFLICT,
        (("p_action IS DISTINCT FROM ops.applied_action(p_paper_account)", "false"),),
        only="who_moves",
    ),
    Mutant(
        "Y116",
        "un conflicto de un svc-risk sin sesión",
        "PR2",
        CONFLICT,
        (("ops.assert_session(p_paper_account, 'svc-risk')", "'x'"),),
        only="only_the_session",
    ),
    Mutant(
        "Y117",
        "resuelta desde otra cuenta",
        "PR5",
        RESOLVE_ACTION,
        ((" AND a.paper_account_id = p_paper_account", ""),),
        only="another_account",
    ),
    Mutant(
        "Y118",
        "resuelta dos veces",
        "PR5",
        RESOLVE_ACTION,
        (("    IF v_state = 'resuelta' THEN\n        RETURN false;\n    END IF;\n", ""),),
        only="could_see_and_did_not",
    ),
    Mutant(
        "Y119",
        "resuelta sin estar en conflicto",
        "PR5",
        RESOLVE_ACTION,
        (("v_state IS DISTINCT FROM 'en_conflicto'", "false"),),
        only="who_moves",
    ),
    Mutant(
        "Y120",
        "un aviso de otra cola, entregado",
        "PR5",
        DELIVER,
        ((" AND e.consumer = 'alertas'", ""),),
        only="taken_once",
    ),
    Mutant(
        "Y121",
        "un aviso entregado que sigue en la cola",
        "PR5",
        DELIVER,
        (
            (
                "    RETURN ops.finish_event(p_event, p_attempt, 'completado', NULL);",
                "    RETURN now();",
            ),
        ),
        only="taken_once",
    ),
    Mutant(
        "Y122",
        "otra evaluación mientras una actuación espera",
        "PR5",
        WRITE,
        (("p_request ->> 'watchdog_action' IS DISTINCT FROM v_watchdog", "false"),),
        only="no_other_evaluation",
    ),
    Mutant(
        "Y123",
        "una actuación integrada sin comprobarla",
        "PR5",
        WRITE,
        (
            (
                "        v_at := ops.assert_repeated(v_watchdog, p_kind, p_request);",
                "        v_at := (p_request ->> 'at')::timestamptz;",
            ),
        ),
        only="only_admits",
    ),
    Mutant(
        "Y124",
        "la acción del propietario, exigida a la actuación",
        "PR5",
        WRITE,
        ((" AND v_watchdog IS NULL\n", "\n"),),
        only="owner_wait",
    ),
    Mutant(
        "Y125",
        "una actuación integrada que sigue esperando",
        "PR5",
        WRITE,
        (
            (
                "    IF v_watchdog IS NOT NULL THEN\n        v_done :=",
                "    IF false THEN\n        v_done :=",
            ),
        ),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y126",
        "integrada, según su estado, cuando se vio",
        "PR6",
        WRITE,
        (("'repetida', v_id, v_now)", "'repetida', v_id, v_at)"),),
        only="only_the_watchdog_saw",
    ),
    Mutant(
        "Y317",
        "la de otra cuenta, si ya está confirmada",
        "PR5",
        ACT,
        (
            (
                "IS DISTINCT FROM p_paper_account THEN\n        RAISE EXCEPTION 'actuacion: of",
                "IS DISTINCT FROM p_paper_account\n        AND NOT EXISTS (\n"
                "            SELECT 1 FROM ops.watchdog_actions a WHERE a.action_id = v_id\n"
                "        )\n    THEN\n        RAISE EXCEPTION 'actuacion: of",
            ),
        ),
        only="same_one",
    ),
    Mutant(
        "Y318",
        "la misma, con otra foto",
        "PR5",
        ACT,
        (
            (
                "IF v_kept IS DISTINCT FROM p_snapshot THEN",
                "IF v_kept IS NULL AND p_snapshot IS NOT NULL THEN",
            ),
        ),
        only="same_one",
    ),
    Mutant(
        "Y319",
        "la misma, sin su foto",
        "PR5",
        ACT,
        (("IF v_kept IS DISTINCT FROM p_snapshot THEN", "IF v_kept <> p_snapshot THEN"),),
        only="same_one",
    ),
)
# The two functions of the recorder (02 §7.7.9)
FEE_MUTANTS = (
    Mutant(
        "Y128",
        "el grabador guarda a nombre de otro",
        "PR13",
        MARKET_FEES,
        (("p_observation || jsonb_build_object('source', 'captura_diaria')", "p_observation"),),
    ),
    Mutant(
        "Y129",
        "la captura de otro, por la diaria",
        "PR13",
        LAST_FEES,
        (("\n        WHERE f.source = 'captura_diaria'", ""),),
    ),
)
# How long a crossing took (02 §7.7.10)
PATH_MUTANTS = (
    Mutant(
        "Y130",
        "unas horas que retroceden prueban igual",
        "PR12",
        PATH,
        (
            (
                "IF p_times IS DISTINCT FROM ARRAY(SELECT t.at FROM unnest(p_times) AS t (at)"
                " ORDER BY t.at) THEN",
                "IF false THEN",
            ),
        ),
        only="proves_only or goes_back",
    ),
    Mutant(
        "Y131",
        "el exceso, desde el principio del minuto",
        "PR12",
        PATH,
        (("v_written > p_until + v_tau", "v_written > p_crossed + v_tau"),),
        only="proves_only or within_the_minute",
    ),
    Mutant(
        "Y132",
        "escrito justo en el plazo, por exceso",
        "PR12",
        PATH,
        (("v_written > p_until", "v_written >= p_until"),),
        only="proves_only",
    ),
    Mutant(
        "Y133",
        "el cumplimiento, desde el final del minuto",
        "PR12",
        PATH,
        (("p_confirmed <= p_crossed", "p_confirmed <= p_until"),),
        only="proves_only",
    ),
    Mutant(
        "Y134",
        "una confirmación anterior a lo escrito",
        "PR12",
        PATH,
        (("p_confirmed >= v_written AND ", ""),),
        only="proves_only",
    ),
    Mutant(
        "Y135",
        "el exceso espera a la confirmación",
        "PR12",
        JUDGE,
        (("WHEN v_confirmed IS NULL THEN 'exceso'", "WHEN v_confirmed IS NULL THEN 'nada'"),),
        only="excess_is_told",
    ),
    Mutant(
        "Y136",
        "la confirmación repite el exceso",
        "PR12",
        JUDGE,
        (("THEN 'exceso' ELSE 'indeterminado' END;", "THEN 'exceso' ELSE 'exceso' END;"),),
        only="excess_is_told",
    ),
    Mutant(
        "Y137",
        "un paso responde de los cruces de otro",
        "PR12",
        JUDGE,
        (
            (
                "\n          AND c.transaction = v_step.transaction"
                " AND c.written_at = v_step.toma_at",
                "",
            ),
        ),
        only="excess_is_told",
    ),
    Mutant(
        "Y138",
        "los tiempos de un paso ya acabado",
        "PR12",
        TIMES,
        ((" AND s.recorded_at = v_at", ""),),
        only="times_are_of_a_step",
    ),
    Mutant(
        "Y139",
        "los tiempos de un paso de otro lote",
        "PR12",
        TIMES,
        (("      AND s.batch_id = p_batch AND", "      AND"),),
        only="times_are_of_a_step",
    ),
    Mutant(
        "Y140",
        "escrito, a la hora en que se tomó la cuenta",
        "PR12",
        TIMES,
        (("clock_timestamp(), p_times", "v_at, p_times"),),
        only="times_are_of_a_step",
    ),
    Mutant(
        "Y141",
        "la hora de otra sesión, por medida",
        "PR12",
        CONFIRM,
        (("IF p_at IS NOT NULL AND v_step.run_id IS DISTINCT FROM v_run THEN", "IF false THEN"),),
        only="only_its_session",
    ),
    Mutant(
        "Y142",
        "una cota, por medida",
        "PR12",
        CONFIRM,
        (("WHEN p_at IS NULL THEN 'acotada'", "WHEN p_at IS NULL THEN 'medida'"),),
        only="only_its_session or excess_is_told",
    ),
    Mutant(
        "Y143",
        "confirmado antes de confirmarse",
        "PR12",
        CONFIRM,
        (("IF v_step.transaction = ", "IF false AND v_step.transaction = "),),
        only="written_once",
    ),
    Mutant(
        "Y144",
        "repetir la confirmación es un error",
        "PR12",
        CONFIRM,
        (("    IF FOUND THEN\n        RETURN v_kind;\n    END IF;\n", ""),),
        only="written_once",
    ),
    Mutant(
        "Y145",
        "la hora de guardarlo, por la de su COMMIT",
        "PR12",
        CONFIRM,
        (("coalesce(p_at, clock_timestamp())", "clock_timestamp()"),),
        only="written_once or keeps_its_hour",
    ),
    Mutant(
        "Y146",
        "el paso de otra cuenta",
        "PR12",
        CONFIRM,
        (("\n      AND t.paper_account_id = p_paper_account;", ";"),),
        only="only_its_session",
    ),
    Mutant(
        "Y147",
        "una vela, por un instante",
        "PR12",
        NOTE,
        (("CASE WHEN p_candle THEN", "CASE WHEN false THEN"),),
        only="candle_is_a_minute or within_the_minute",
    ),
    Mutant(
        "Y148",
        "el objetivo de una vela, a la mitad de su minuto",
        "PR12",
        WRITE_LOT,
        (
            (
                "v_crossed := CASE WHEN v_candle THEN date_trunc('minute', v_economic)"
                " ELSE v_economic END;",
                "v_crossed := v_economic;",
            ),
        ),
        only="candle_is_a_minute",
    ),
    Mutant(
        "Y149",
        "el lote de un stop no se mide",
        "PR12",
        WRITE_LOT,
        (
            (
                "    IF v_class = 'stop' THEN\n        SELECT c.triggered_at,",
                "    IF false THEN\n        SELECT c.triggered_at,",
            ),
        ),
        only="two_paths and stop",
    ),
    Mutant(
        "Y150",
        "el cruce de un stop no se mide",
        "PR12",
        WRITE_CROSSING,
        (
            (
                "    v_late := trading.note_crossing(\n"
                "        p_paper_account, p_at, v_position, 'stop:' || v_stop, 'orden',"
                " v_triggered,\n"
                "        p_crossing ->> 'observation' LIKE 'vela:%'\n"
                "    );\n",
                "",
            ),
        ),
        only="excess_is_told",
    ),
    Mutant(
        "Y151",
        "se cambian las filas de la medida",
        "PR12",
        drop=PATH_ROW_TRIGGERS,
        only="is_not_rewritten",
    ),
    Mutant(
        "Y152",
        "se vacían las tablas de la medida",
        "PR12",
        drop=PATH_TRUNCATE_TRIGGERS,
        only="is_not_rewritten",
    ),
)
# What the base keeps of the minutes without trades (02 §7.6.4)
QUIET_MUTANTS = (
    Mutant(
        "Y160",
        "una lista recibida antes de pedirla",
        "G5",
        QUIET,
        (("v_received < v_requested", "false"),),
        only="hold_up",
    ),
    Mutant(
        "Y161",
        "una lista recibida más tarde que ahora",
        "G5",
        QUIET,
        (("OR v_received > clock_timestamp()", "OR false"),),
        only="hold_up",
    ),
    Mutant(
        "Y162",
        "una lista sin la hora de su petición",
        "G5",
        QUIET,
        (("v_requested IS NULL OR v_received IS NULL", "v_received IS NULL"),),
        only="hold_up",
    ),
    Mutant(
        "Y163",
        "un error de KuCoin, como una lista",
        "G5",
        QUIET,
        (("v_answer ->> 'code' IS DISTINCT FROM '200000'", "false"),),
        only="hold_up",
    ),
    Mutant(
        "Y164",
        "la lista del otro mercado",
        "G5",
        QUIET,
        (("v_answer #>> '{data,tradeType}' IS DISTINCT FROM v_market", "false"),),
        only="hold_up",
    ),
    Mutant(
        "Y165",
        "una operación sin hora",
        "G5",
        QUIET,
        (
            ("jsonb_typeof(t.value -> 'ts') IS DISTINCT FROM 'number'", "false"),
            ("OR t.value ->> 'ts' !~ '^[1-9][0-9]{0,18}$'", ""),
        ),
        only="hold_up",
    ),
    Mutant(
        "Y166",
        "la hora de una operación, en un texto",
        "G5",
        QUIET,
        (("jsonb_typeof(t.value -> 'ts') IS DISTINCT FROM 'number'", "t.value -> 'ts' IS NULL"),),
        only="hold_up",
    ),
    Mutant(
        "Y167",
        "la hora de una operación, con decimales",
        "G5",
        QUIET,
        (("OR t.value ->> 'ts' !~ '^[1-9][0-9]{0,18}$'", ""),),
        only="hold_up",
    ),
    Mutant(
        "Y168",
        "una operación sin secuencia",
        "G5",
        QUIET,
        (("jsonb_typeof(t.value -> 'sequence') IS DISTINCT FROM 'number'", "false"),),
        only="hold_up",
    ),
    Mutant(
        "Y169",
        "la operación de antes, la más antigua",
        "G5",
        QUIET,
        (
            (
                (
                    "ORDER BY (t.value ->> 'ts')::int8 DESC, (t.value ->>"
                    " 'sequence')::numeric DESC LIMIT 1"
                ),
                ("ORDER BY (t.value ->> 'ts')::int8, (t.value ->> 'sequence')::numeric LIMIT 1"),
            ),
        ),
        only="read_a_list_alike or hold_up",
    ),
    Mutant(
        "Y170",
        "la operación de después, la última",
        "G5",
        QUIET,
        (
            (
                ("ORDER BY (t.value ->> 'ts')::int8, (t.value ->> 'sequence')::numeric LIMIT 1"),
                (
                    "ORDER BY (t.value ->> 'ts')::int8 DESC, (t.value ->>"
                    " 'sequence')::numeric LIMIT 1"
                ),
            ),
        ),
        only="read_a_list_alike or hold_up",
    ),
    Mutant(
        "Y171",
        "la del final justo del minuto no es de después",
        "G5",
        QUIET,
        (
            (
                "WHERE (t.value ->> 'ts')::int8 >= v_start + 60000000000",
                "WHERE (t.value ->> 'ts')::int8 > v_start + 60000000000",
            ),
        ),
        only="read_a_list_alike",
    ),
    Mutant(
        "Y172",
        "sin ninguna de antes",
        "G5",
        QUIET,
        (
            ("v_before.time IS NULL OR", "false OR"),
            ("OR v_asked ->> 'before' IS DISTINCT FROM v_before.sequence", ""),
        ),
        only="hold_up",
    ),
    Mutant(
        "Y173",
        "sin ninguna de después",
        "G5",
        QUIET,
        (
            ("OR v_after.time IS NULL", ""),
            ("OR v_asked ->> 'after' IS DISTINCT FROM v_after.sequence", ""),
        ),
        only="hold_up",
    ),
    Mutant(
        "Y174",
        "una lista pedida antes de que acabe el minuto",
        "G5",
        QUIET,
        (("v_requested < v_minute + interval '1 minute'", "false"),),
        only="hold_up",
    ),
    Mutant(
        "Y175",
        "otra operación de antes que la que dice el grabador",
        "G5",
        QUIET,
        (("OR v_asked ->> 'before' IS DISTINCT FROM v_before.sequence", ""),),
        only="hold_up",
    ),
    Mutant(
        "Y176",
        "otra operación de después que la que dice el grabador",
        "G5",
        QUIET,
        (("OR v_asked ->> 'after' IS DISTINCT FROM v_after.sequence", ""),),
        only="hold_up",
    ),
    Mutant(
        "Y177",
        "un minuto con una operación en la lista",
        "G5",
        QUIET,
        (
            (
                (
                    "OR EXISTS (\n"
                    "                SELECT 1 FROM jsonb_array_elements(v_trades) AS t"
                    " (value)\n"
                    "                WHERE (t.value ->> 'ts')::int8 >= v_start\n"
                    "                  AND (t.value ->> 'ts')::int8 < v_start +"
                    " 60000000000\n"
                    "            )"
                ),
                "",
            ),
        ),
        only="read_a_list_alike or hold_up",
    ),
    Mutant(
        "Y178",
        "la del primer instante del minuto no cuenta",
        "G5",
        QUIET,
        (
            (
                ("WHERE (t.value ->> 'ts')::int8 >= v_start\n"),
                ("WHERE (t.value ->> 'ts')::int8 > v_start\n"),
            ),
        ),
        only="read_a_list_alike",
    ),
    Mutant(
        "Y179",
        "un instrumento sin cobertura",
        "G5",
        QUIET,
        (
            (
                ("IF NOT EXISTS (\n            SELECT 1 FROM market.feed_coverage c"),
                ("IF false AND NOT EXISTS (\n            SELECT 1 FROM market.feed_coverage c"),
            ),
        ),
        only="only_what_is_covered or hold_up",
    ),
    Mutant(
        "Y180",
        "un minuto de antes de la cobertura",
        "G5",
        QUIET,
        (("AND c.desde < v_minute + interval '1 minute'", ""),),
        only="only_what_is_covered",
    ),
    Mutant(
        "Y181",
        "el minuto en que empieza la cobertura, fuera",
        "G5",
        QUIET,
        (("AND c.desde < v_minute + interval '1 minute'", "AND c.desde < v_minute"),),
        only="only_what_is_covered",
    ),
    Mutant(
        "Y182",
        "un minuto de después de la cobertura",
        "G5",
        QUIET,
        (("AND z.hasta <= v_minute", "AND false"),),
        only="only_what_is_covered",
    ),
    Mutant(
        "Y183",
        "el minuto en que acaba la cobertura, fuera",
        "G5",
        QUIET,
        (("AND z.hasta <= v_minute", "AND z.hasta <= v_minute + interval '1 minute'"),),
        only="only_what_is_covered",
    ),
    Mutant(
        "Y184",
        "un minuto ya acreditado es un error",
        "G5",
        QUIET,
        (
            (
                "WHERE q.market = v_market AND q.symbol = v_symbol AND q.minute = v_minute",
                "WHERE false",
            ),
        ),
        only="credits_the_minutes",
    ),
    Mutant(
        "Y185",
        "una operación del alimento no lo impide",
        "G5",
        TRADE_KNOWN,
        (("AND t.recibido >= p_minute - interval '5 minutes'", "AND false"),),
        only="another_way",
    ),
    Mutant(
        "Y186",
        "una recibida mucho antes no lo impide",
        "G5",
        TRADE_KNOWN,
        (("AND t.adelantada", "AND false"),),
        only="another_way",
    ),
    Mutant(
        "Y187",
        "una del minuto siguiente lo impide",
        "G5",
        TRADE_KNOWN,
        (
            (
                (
                    "AND t.recibido >= p_minute - interval '5 minutes'\n"
                    "          AND t.kucoin_time::numeric >= v_start\n"
                    "          AND t.kucoin_time::numeric < v_start + 60000000000"
                ),
                (
                    "AND t.recibido >= p_minute - interval '5 minutes'\n"
                    "          AND t.kucoin_time::numeric >= v_start\n"
                    "          AND t.kucoin_time::numeric <= v_start + 60000000000"
                ),
            ),
        ),
        only="another_way",
    ),
    Mutant(
        "Y188",
        "una vela sin volumen lo impide",
        "G5",
        TRADE_KNOWN,
        ((" AND c.volume > 0", ""),),
        only="another_way",
    ),
    Mutant(
        "Y189",
        "una vela con volumen no lo impide",
        "G5",
        TRADE_KNOWN,
        (("c.volume > 0", "false"),),
        only="another_way",
    ),
    Mutant(
        "Y190",
        "una vela del WebSocket sin operaciones lo impide",
        "G5",
        TRADE_KNOWN,
        ((("\n          AND w.traded"), ""),),
        only="another_way",
    ),
    Mutant(
        "Y191",
        "una vela del WebSocket no lo impide",
        "G5",
        TRADE_KNOWN,
        (("AND w.traded", "AND false"),),
        only="another_way",
    ),
    Mutant(
        "Y192",
        "una vela tardía sin volumen lo impide",
        "G5",
        TRADE_KNOWN,
        ((("\n          AND w.volume > 0"), ""),),
        only="another_way",
    ),
    Mutant(
        "Y193",
        "una vela tardía no lo impide",
        "G5",
        TRADE_KNOWN,
        (("AND w.volume > 0", "AND false"),),
        only="another_way",
    ),
    Mutant(
        "Y194",
        "una operación tardía no lo impide",
        "G5",
        TRADE_KNOWN,
        (("AND l.minute_start = p_minute", "AND false"),),
        only="another_way",
    ),
    Mutant(
        "Y195",
        "un flujo sin mensajes lo impide",
        "G5",
        TRADE_KNOWN,
        ((" AND q.messages > 0", ""),),
        only="another_way",
    ),
    Mutant(
        "Y196",
        "los mensajes del minuto no lo impiden",
        "G5",
        TRADE_KNOWN,
        (("q.messages > 0", "false"),),
        only="another_way",
    ),
    Mutant(
        "Y197",
        "una lista por cada minuto",
        "G5",
        QUIET,
        ((("                v_kept := true;\n"), ""),),
        only="credits_the_minutes",
    ),
    Mutant(
        "Y198",
        "una lista que no acredita nada se guarda",
        "G5",
        QUIET,
        (
            (
                (
                    "            v_said := v_said || jsonb_build_object(v_asked ->>"
                    " 'minute', 'con_operaciones');"
                ),
                (
                    "            v_said := v_said || jsonb_build_object(v_asked ->>"
                    " 'minute', 'con_operaciones');\n"
                    "            INSERT INTO market.quiet_lists (market, symbol,"
                    " requested_at, received_at, body, body_sha256) VALUES (v_market,"
                    " v_symbol, v_requested, v_received, v_body,"
                    " encode(sha256(convert_to(v_body, 'UTF8')), 'hex')) ON CONFLICT DO"
                    " NOTHING;"
                ),
            ),
        ),
        only="another_way",
    ),
    Mutant(
        "Y199",
        "el lote que se miró, el primero",
        "G5",
        QUIET,
        (("SELECT max(b.batch_id) INTO v_batch", "SELECT min(b.batch_id) INTO v_batch"),),
        only="credits_the_minutes",
    ),
    Mutant(
        "Y200",
        "se cambia o se borra una acreditación",
        "G5",
        drop=QUIET_ROW_TRIGGERS,
        only="by_its_function",
    ),
    Mutant(
        "Y201",
        "se vacían las tablas de las acreditaciones",
        "G5",
        drop=QUIET_TRUNCATE_TRIGGERS,
        only="by_its_function",
    ),
)
# R18: the mark of a T_k that never came (§7.6.5)
SUPPOSED_MUTANTS = (
    Mutant(
        "Y210",
        "un paso sin su lote",
        "R18",
        SUPPOSED,
        (
            (
                "    IF NOT FOUND THEN\n        RAISE EXCEPTION 'insumo_ausente: there is no batch",
                "    IF false THEN\n        RAISE EXCEPTION 'insumo_ausente: there is no batch",
            ),
        ),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y211",
        "se supone un mark que el corte ya tiene",
        "R18",
        SUPPOSED,
        (
            (
                "    IF EXISTS (\n        SELECT 1 FROM market.feed_marks m",
                "    IF false AND EXISTS (\n        SELECT 1 FROM market.feed_marks m",
            ),
        ),
        only="true_mark_is",
    ),
    Mutant(
        "Y212",
        "un mark posterior al corte cuenta",
        "R18",
        SUPPOSED,
        (
            (
                "m.kucoin_time = div(v_ms, 1)::text\n          AND m.batch_id <= p_batch",
                "m.kucoin_time = div(v_ms, 1)::text",
            ),
        ),
        only="true_mark_is",
    ),
    Mutant(
        "Y213",
        "una vela registrada después del corte",
        "R18",
        SUPPOSED,
        ((" AND c.recorded_at <= v_until", ""),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y214",
        "basta una de las dos velas",
        "R18",
        SUPPOSED,
        (("v_candles <> 2", "v_candles < 1"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y215",
        "no hace falta que el canal haya pasado",
        "R18",
        SUPPOSED,
        (("    IF p_passed IS NULL OR NOT EXISTS (", "    IF false AND NOT EXISTS ("),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y216",
        "sirve un mark de antes del cobro",
        "R18",
        SUPPOSED,
        (("m.kucoin_time::numeric > v_ms", "m.kucoin_time::numeric <> v_ms"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y217",
        "sirve un mark recibido después del corte",
        "R18",
        SUPPOSED,
        (("m.recibido = p_passed AND m.batch_id <= p_batch", "m.recibido = p_passed"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y218",
        "se paga con el mejor extremo",
        "R18",
        SUPPOSED,
        (("CASE WHEN p_pays THEN", "CASE WHEN NOT p_pays THEN"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y219",
        "un margen menor por arriba",
        "R18",
        SUPPOSED,
        (("v_high * 1.05", "v_high * 1.04"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y220",
        "un margen menor por abajo",
        "R18",
        SUPPOSED,
        (("v_low * 0.95", "v_low * 0.96"),),
        only="supposed_from and kind1",
    ),
    Mutant(
        "Y221",
        "se conoce sin esperar a que el canal pase",
        "R18",
        SUPPOSED,
        (("greatest(v_recorded, p_passed)", "v_recorded"),),
        only="true_mark_is",
    ),
    Mutant(
        "Y222",
        "se conoce sin esperar a las velas",
        "R18",
        SUPPOSED,
        (("greatest(v_recorded, p_passed)", "p_passed"),),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y223",
        "el valor supuesto no se compara",
        "R18",
        WRITE_FUNDING,
        (
            (
                "(v_mark ->> 'value')::numeric IS DISTINCT FROM (v_supposed ->> 'value')::numeric",
                "false",
            ),
        ),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y224",
        "la hora de lo supuesto no se compara",
        "R18",
        WRITE_FUNDING,
        (
            (
                "            OR (v_mark ->> 'available_at')::timestamptz\n"
                "                IS DISTINCT FROM (v_supposed ->> 'available_at')::timestamptz\n",
                "",
            ),
        ),
        only="supposed_from and kind0",
    ),
    Mutant(
        "Y225",
        "con una tasa de cero también paga",
        "R18",
        WRITE_FUNDING,
        (
            (
                "(v_rate ->> 'value')::numeric > 0, p_batch",
                "(v_rate ->> 'value')::numeric >= 0, p_batch",
            ),
        ),
        only="supposed_from and kind3",
    ),
    Mutant(
        "Y226",
        "quién paga no depende del lado",
        "R18",
        WRITE_FUNDING,
        (
            (
                "            v_position.direction * (v_rate ->> 'value')::numeric > 0",
                "            (v_rate ->> 'value')::numeric > 0",
            ),
        ),
        only="supposed_from and kind1",
    ),
    Mutant(
        "Y227",
        "lo asentado no dice que se supuso",
        "R18",
        WRITE_FUNDING,
        (("v_mark ->> 'supposed', v_rate", "NULL, v_rate"),),
        only="supposed_from and kind0",
    ),
)
# What the owner gives up (02 §7.6.6)
WAIVER_MUTANTS = (
    Mutant(
        "Y230",
        "la misma petición, con otro contenido",
        "R19",
        ASK,
        (("            OR v_existing.request_sha256 <> v_sha256\n", ""),),
        only="only_what",
    ),
    Mutant(
        "Y231",
        "la misma petición, sin mirar lo que sobra",
        "R19",
        ASK,
        (("sha256(convert_to(p_request::text", "sha256(convert_to((p_request - 'nota')::text"),),
        only="only_what",
    ),
    Mutant(
        "Y232",
        "el resultado de otra cuenta",
        "R19",
        ASK,
        (
            (
                "    WHERE r.result_id = v_result AND r.paper_account_id = p_paper_account\n",
                "    WHERE r.result_id = v_result\n",
            ),
        ),
        only="only_what",
    ),
    Mutant(
        "Y233",
        "una vida ya soltada",
        "R19",
        ASK,
        (
            (
                "FROM trading.life_releases l WHERE l.reservation_id",
                "FROM trading.life_releases l WHERE false AND l.reservation_id",
            ),
        ),
        only="gives_up",
    ),
    Mutant(
        "Y234",
        "con la posición abierta",
        "R19",
        ASK,
        (
            (
                "IF trading.open_quantity(p_paper_account, v_step.position_id) > 0 OR NOT EXISTS (",
                "IF false AND NOT EXISTS (",
            ),
        ),
        only="only_what",
    ),
    Mutant(
        "Y235",
        "cualquier revisión",
        "R19",
        ASK,
        (("    IF v_last IS DISTINCT FROM v_revision THEN", "    IF false THEN"),),
        only="only_what",
    ),
    Mutant(
        "Y236",
        "uno con cota",
        "R19",
        ASK,
        (("    IF v_bounded THEN", "    IF false THEN"),),
        only="only_what",
    ),
    Mutant(
        "Y237",
        "con el último paso agotado",
        "R19",
        ASK,
        (("    IF v_step.exhausted OR NOT v_step.settled", "    IF NOT v_step.settled"),),
        only="only_what",
    ),
    Mutant(
        "Y238",
        "con algo asentado después del último paso",
        "R19",
        ASK,
        (("    IF v_step.exhausted OR NOT v_step.settled OR", "    IF v_step.exhausted OR"),),
        only="only_what",
    ),
    Mutant(
        "Y239",
        "sin que el último paso haya simulado",
        "R19",
        ASK,
        ((" OR v_step.open_ends IS NULL\n", "\n"),),
        only="only_what",
    ),
    Mutant(
        "Y240",
        "con otro peor final que el que se sabe",
        "R19",
        ASK,
        (
            (
                "        OR v_step.worst_known IS DISTINCT FROM (p_request ->> 'worst')::numeric\n",
                "",
            ),
        ),
        only="only_what",
    ),
    Mutant(
        "Y241",
        "con otro número de finales pendientes",
        "R19",
        ASK,
        (("        OR v_step.open_ends IS DISTINCT FROM (p_request ->> 'open')::int4\n", ""),),
        only="only_what",
    ),
    Mutant(
        "Y242",
        "una ya resuelta",
        "R19",
        ASK,
        (("    IF trading.is_resolved(v_result, v_revision) THEN", "    IF false THEN"),),
        only="gives_up",
    ),
    Mutant(
        "Y243",
        "dos peticiones a la vez",
        "R19",
        ASK,
        (
            (
                "WHERE r.result_id = v_result AND r.expires_at >= v_at AND NOT EXISTS",
                "WHERE false AND r.expires_at >= v_at AND NOT EXISTS",
            ),
        ),
        only="only_what",
    ),
    Mutant(
        "Y244",
        "una caducada estorba a la siguiente",
        "R19",
        ASK,
        (
            (
                "WHERE r.result_id = v_result AND r.expires_at >= v_at AND NOT EXISTS",
                "WHERE r.result_id = v_result AND NOT EXISTS",
            ),
        ),
        only="expires",
    ),
    Mutant(
        "Y245",
        "la petición dura un día",
        "R19",
        ASK,
        (("interval '5 minutes'", "interval '1 day'"),),
        only="expires",
    ),
    Mutant(
        "Y246",
        "la caducada no se dice",
        "R19",
        RESOLUTION_VIEW,
        (("coalesce(e.outcome, CASE WHEN p_at > r.expires_at THEN 'caducada' END)", "e.outcome"),),
        only="expires",
    ),
    Mutant(
        "Y247",
        "vale para cualquier revisión",
        "R19",
        IS_RESOLVED,
        ((" AND r.revision = p_revision", ""),),
        only="only_for_the_revision",
    ),
    Mutant(
        "Y248",
        "vale sin haberse aplicado",
        "R19",
        IS_RESOLVED,
        ((" AND e.outcome = 'aplicada'", ""),),
        only="expires",
    ),
    Mutant(
        "Y249",
        "la petición de otra cuenta",
        "R19",
        APPLY,
        (
            (
                "    WHERE r.audit_id = p_audit AND r.paper_account_id = p_paper_account;",
                "    WHERE r.audit_id = p_audit;",
            ),
        ),
        only="only_what",
    ),
    Mutant(
        "Y250",
        "dos finales",
        "R19",
        APPLY,
        (
            (
                "    IF FOUND THEN\n        RETURN v_outcome;",
                "    IF false THEN\n        RETURN v_outcome;",
            ),
        ),
        only="gives_up",
    ),
    Mutant(
        "Y251",
        "se aplica fuera de plazo",
        "R19",
        APPLY,
        (("    IF v_at > v_asked.expires_at THEN", "    IF false THEN"),),
        only="expires",
    ),
    Mutant(
        "Y252",
        "se aplica a otra revisión",
        "R19",
        APPLY,
        (("    ELSIF v_last <> v_asked.revision THEN", "    ELSIF false THEN"),),
        only="only_for_the_revision",
    ),
    Mutant(
        "Y253",
        "se aplica sin su paso",
        "R19",
        APPLY,
        (
            (
                "    ELSIF NOT trading.is_up_to_date(v_reservation, p_batch, v_at) THEN",
                "    ELSIF false THEN",
            ),
        ),
        only="waits_for_all",
    ),
    Mutant(
        "Y254",
        "renunciar demuestra algo",
        "R19",
        APPLY,
        (
            (
                "        IF p_classification ->> 'state' IS DISTINCT FROM 'no_verificable' THEN",
                "        IF false THEN",
            ),
        ),
        only="waits_for_all",
    ),
    Mutant(
        "Y255",
        "aplicarla no clasifica",
        "R19",
        APPLY,
        (
            (
                "v_done := trading.classify_result(",
                "v_done := jsonb_build_array(",
            ),
        ),
        only="gives_up",
    ),
    Mutant(
        "Y256",
        "basta un paso agotado",
        "R19",
        UP_TO_DATE,
        ((" AND NOT s.exhausted", ""),),
        only="waits_for_all",
    ),
    Mutant(
        "Y257",
        "basta un paso con algo asentado después",
        "R19",
        UP_TO_DATE,
        (("      AND s.settled AND s.open_ends IS NOT NULL", "      AND s.open_ends IS NOT NULL"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y258",
        "basta un paso que no simuló",
        "R19",
        UP_TO_DATE,
        (("      AND s.settled AND s.open_ends IS NOT NULL", "      AND s.settled"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y259",
        "no hace falta que sea el último lote",
        "R19",
        UP_TO_DATE,
        (
            (
                "    IF NOT FOUND OR p_batch IS DISTINCT FROM (",
                "    IF NOT FOUND OR false AND p_batch IS DISTINCT FROM (",
            ),
        ),
        only="waits_for_all",
    ),
    Mutant(
        "Y260",
        "solo desde la entrada",
        "R19",
        UP_TO_DATE,
        (("c.consumed_at - interval '1 day'", "c.consumed_at"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y261",
        "desde siempre",
        "R19",
        UP_TO_DATE,
        (
            (
                "          AND f.funding_time >= v_from AND f.recorded_at > v_mark",
                "          AND f.recorded_at > v_mark",
            ),
        ),
        only="waits_for_all",
    ),
    Mutant(
        "Y262",
        "una tasa registrada después",
        "R19",
        UP_TO_DATE,
        (("f.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y263",
        "una vela registrada después",
        "R19",
        UP_TO_DATE,
        (("c.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y264",
        "una vela del WebSocket registrada después",
        "R19",
        UP_TO_DATE,
        (("w.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y265",
        "una vela que llega tarde registrada después",
        "R19",
        UP_TO_DATE,
        (("l.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y266",
        "el estado de un minuto, después",
        "R19",
        UP_TO_DATE,
        (("m.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y267",
        "la calidad de un minuto, después",
        "R19",
        UP_TO_DATE,
        (("d.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y268",
        "unas operaciones tardías registrada después",
        "R19",
        UP_TO_DATE,
        (("t.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y269",
        "un minuto acreditado, después",
        "R19",
        UP_TO_DATE,
        (("q.recorded_at > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y270",
        "una comprobación registrada después",
        "R19",
        UP_TO_DATE,
        (("k.conocido > v_mark", "false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y271",
        "las velas del last, no",
        "R19",
        UP_TO_DATE,
        (("c.series IN ('last', 'mark', 'index')", "c.series IN ('mark', 'index')"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y272",
        "las velas del mark, no",
        "R19",
        UP_TO_DATE,
        (("c.series IN ('last', 'mark', 'index')", "c.series IN ('last', 'index')"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y273",
        "las velas del index, no",
        "R19",
        UP_TO_DATE,
        (("c.series IN ('last', 'mark', 'index')", "c.series IN ('last', 'mark')"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y274",
        "el paso no guarda su peor final",
        "R19",
        STEP,
        (("worst_known = p_worst, ", ""),),
        only="gives_up",
    ),
    Mutant(
        "Y275",
        "el paso no guarda cuántos faltan",
        "R19",
        STEP,
        (("open_ends = p_open, ", ""),),
        only="gives_up",
    ),
    Mutant(
        "Y276",
        "soltar una sin cota y sin renuncia",
        "R19",
        RELEASE_LIFE,
        (
            (
                "    v_resolved := trading.is_resolved(v_result, v_revision);",
                "    v_resolved := true;",
            ),
        ),
        only="gives_up",
    ),
    Mutant(
        "Y277",
        "soltarla antes de las 49 h",
        "R19",
        RELEASE_LIFE,
        (("interval '49 hours'", "interval '48 hours'"),),
        only="gives_up",
    ),
    Mutant(
        "Y278",
        "se cambia o se borra lo que se pidió, o su final",
        "R19",
        drop=OWNER_ROW_TRIGGERS,
        only="gives_up",
    ),
    Mutant(
        "Y279",
        "se vacían las tablas de lo que se pidió",
        "R19",
        drop=OWNER_TRUNCATE_TRIGGERS,
        only="gives_up",
    ),
    Mutant(
        "Y315",
        "lo declarado tras la marca no se espera",
        "R19",
        UP_TO_DATE,
        (("WHERE i.position_id = v_step.position_id AND i.recorded_at > v_mark", "WHERE false"),),
        only="waits_for_all",
    ),
    Mutant(
        "Y316",
        "se espera lo declarado de otra vida",
        "R19",
        UP_TO_DATE,
        (("WHERE i.position_id = v_step.position_id AND i.recorded_at", "WHERE i.recorded_at"),),
        only="waits_for_all",
    ),
)
# What the owner declares (02 §7.6.6)
DECLARED_MUTANTS = (
    Mutant(
        "Y280",
        "la misma declaración con otro contenido",
        "R19",
        DECLARE,
        (("            OR v_existing.request_sha256 <> v_sha256\n", ""),),
        only="declared_once",
    ),
    Mutant(
        "Y281",
        "la misma declaración con otro motivo",
        "R19",
        DECLARE,
        (("sha256(convert_to(p_request::text", "sha256(convert_to((p_request - 'reason')::text"),),
        only="declared_once",
    ),
    Mutant(
        "Y282",
        "la misma declaración con algo de más",
        "R19",
        DECLARE,
        (("sha256(convert_to(p_request::text", "sha256(convert_to((p_request - 'nota')::text"),),
        only="declared_once",
    ),
    Mutant(
        "Y283",
        "la misma declaración con el instante escrito de otra forma",
        "R19",
        DECLARE,
        (
            (
                "sha256(convert_to(p_request::text",
                "sha256(convert_to((p_request - 'moment'"
                " || jsonb_build_object('m', v_moment))::text",
            ),
        ),
        only="declared_once",
    ),
    Mutant(
        "Y284",
        "la misma declaración con el número escrito de otra forma",
        "R19",
        DECLARE,
        (
            (
                "sha256(convert_to(p_request::text",
                "sha256(convert_to((p_request - 'value'"
                " || jsonb_build_object('v', trim_scale(v_value)))::text",
            ),
        ),
        only="never_came",
    ),
    Mutant(
        "Y285",
        "la misma declaración, de otra cuenta",
        "R19",
        DECLARE,
        (
            (
                "        IF v_existing.paper_account_id <> p_paper_account\n            OR ",
                "        IF ",
            ),
        ),
        only="declared_once",
    ),
    Mutant(
        "Y286",
        "lo declara otra clase",
        "R19",
        DECLARE,
        (("ARRAY['propietario']", "ARRAY['propietario', 'broker']"),),
        only="goes_on",
    ),
    Mutant(
        "Y287",
        "la vida de otra cuenta",
        "R19",
        DECLARE,
        (
            (
                "    WHERE p.paper_account_id = p_paper_account AND p.position_id = v_position\n",
                "    WHERE p.position_id = v_position\n",
            ),
        ),
        only="goes_on",
    ),
    Mutant(
        "Y288",
        "una vida ya soltada",
        "R19",
        DECLARE,
        (("WHERE l.reservation_id = p.reservation_id", "WHERE false"),),
        only="goes_on",
    ),
    Mutant(
        "Y289",
        "un minuto de antes de la vida",
        "R19",
        DECLARE,
        (
            (
                "v_kind = 'minuto_vacio' AND v_moment >= v_since - interval '1 day'\n",
                "v_kind = 'minuto_vacio'\n",
            ),
        ),
        only="minute_that_never",
    ),
    Mutant(
        "Y290",
        "un instante que no es un minuto",
        "R19",
        DECLARE,
        (("        AND v_moment = date_trunc('minute', v_moment)\n", ""),),
        only="minute_that_never",
    ),
    Mutant(
        "Y291",
        "un minuto que todavía puede llegar",
        "R19",
        DECLARE,
        (
            (
                "IF v_at <= v_moment + interval '1 day 1 minute' THEN",
                "IF v_at <= v_moment + interval '1 day' THEN",
            ),
        ),
        only="minute_that_never",
    ),
    Mutant(
        "Y292",
        "un minuto con su vela",
        "R19",
        DECLARE,
        (("              AND c.open_time = v_moment\n", "              AND false\n"),),
        only="minute_that_did",
    ),
    Mutant(
        "Y293",
        "una vela tardía lo resuelve",
        "R19",
        DECLARE,
        (("              AND c.recorded_at <= v_moment + interval '1 day 1 minute'\n", ""),),
        only="minute_that_did",
    ),
    Mutant(
        "Y294",
        "un minuto ya acreditado",
        "R19",
        DECLARE,
        (("AND q.minute = v_moment", "AND false"),),
        only="minute_that_did",
    ),
    Mutant(
        "Y295",
        "una lista tardía lo resuelve",
        "R19",
        DECLARE,
        (("              AND q.recorded_at <= v_moment + interval '1 day 1 minute'\n", ""),),
        only="minute_that_did",
    ),
    Mutant(
        "Y296",
        "un minuto con una operación conocida",
        "R19",
        DECLARE,
        ((") OR market.trade_known(", ") OR false AND market.trade_known("),),
        only="minute_that_did",
    ),
    Mutant(
        "Y297",
        "una tasa en Spot",
        "R19",
        DECLARE,
        (("ELSIF v_kind = 'tasa' AND v_market = 'FUTURES'\n", "ELSIF v_kind = 'tasa'\n"),),
        only="contract_has_rates",
    ),
    Mutant(
        "Y298",
        "una tasa de un instante sin cobro",
        "R19",
        DECLARE,
        (
            (
                "v_moment = ANY(trading.funding_instants(v_symbol, v_since, v_moment))",
                "true",
            ),
        ),
        only="rate_that",
    ),
    Mutant(
        "Y299",
        "una tasa que todavía puede llegar",
        "R19",
        DECLARE,
        (("IF v_at <= v_moment + interval '1 day' THEN", "IF false THEN"),),
        only="rate_that",
    ),
    Mutant(
        "Y300",
        "una tasa que ya llegó",
        "R19",
        DECLARE,
        (("              AND f.funding_time = v_moment\n", "              AND false\n"),),
        only="rate_that",
    ),
    Mutant(
        "Y301",
        "un dato declarado dos veces",
        "R19",
        DECLARE,
        (
            (
                "WHERE d.position_id = v_position AND d.kind = v_kind AND d.moment = v_moment",
                "WHERE false",
            ),
        ),
        only="minute_that_never",
    ),
    Mutant(
        "Y302",
        "se conoce desde su instante",
        "R19",
        DECLARE,
        (
            (
                "        v_sha256, session_user::text, v_at\n",
                "        v_sha256, session_user::text, v_moment\n",
            ),
        ),
        only="minute_that_never",
    ),
    Mutant(
        "Y303",
        "la respuesta no dice desde cuándo",
        "R19",
        DECLARED_VIEW,
        (("'recorded_at', d.recorded_at", "'recorded_at', d.moment"),),
        only="minute_that_never",
    ),
    Mutant(
        "Y304",
        "se asienta lo declarado con la tasa de verdad en el corte",
        "R19",
        WRITE_FUNDING,
        (("AND r.funding_time = v_time AND r.recorded_at <= v_until", "AND false"),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y305",
        "la tasa de verdad de después del corte lo impide",
        "R19",
        WRITE_FUNDING,
        (
            (
                "AND r.funding_time = v_time AND r.recorded_at <= v_until",
                "AND r.funding_time = v_time",
            ),
        ),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y306",
        "se asienta una declaración que no existe",
        "R19",
        WRITE_FUNDING,
        (
            (
                "WHERE d.audit_id = v_rate ->> 'declared' AND d.position_id = v_id",
                "WHERE d.position_id = v_id",
            ),
        ),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y307",
        "la declaración de otra posición",
        "R19",
        WRITE_FUNDING,
        (
            (
                "WHERE d.audit_id = v_rate ->> 'declared' AND d.position_id = v_id",
                "WHERE d.audit_id = v_rate ->> 'declared'",
            ),
        ),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y308",
        "la de otro cobro",
        "R19",
        WRITE_FUNDING,
        (("AND d.kind = 'tasa' AND d.moment = v_time", "AND d.kind = 'tasa'"),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y309",
        "con otro valor",
        "R19",
        WRITE_FUNDING,
        (("              AND d.value = (v_rate ->> 'value')::numeric\n", ""),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y310",
        "conocida antes de declararse",
        "R19",
        WRITE_FUNDING,
        (("              AND d.recorded_at = (v_rate ->> 'available_at')::timestamptz\n", ""),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y311",
        "en un corte anterior a la declaración",
        "R19",
        WRITE_FUNDING,
        (("              AND d.recorded_at <= v_until\n", ""),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y312",
        "lo asentado no dice que se declaró",
        "R19",
        WRITE_FUNDING,
        (("v_mark ->> 'supposed', v_rate ->> 'declared',", "v_mark ->> 'supposed', NULL,"),),
        only="settled_as_it_was_said",
    ),
    Mutant(
        "Y313",
        "se cambia o se borra lo declarado",
        "R19",
        drop=("declared_inputs_solo_insercion",),
        only="never_changes",
    ),
    Mutant(
        "Y314",
        "se vacía la tabla de lo declarado",
        "R19",
        drop=("declared_inputs_sin_vaciado",),
        only="never_changes",
    ),
)
# What contradicts a released life (02 §7.6.6)
OBJECTED_MUTANTS = (
    Mutant(
        "Y320",
        "la primera evidencia, y no la última",
        "R20",
        OBJECT,
        (("ORDER BY v.revision DESC", "ORDER BY v.revision"),),
        only="last_evidence",
    ),
    Mutant(
        "Y321",
        "un minuto declarado no se mira",
        "R20",
        OBJECT,
        (
            (
                "WHERE s.kind IN ('lista_sin_saltos', 'minuto_vacio')",
                "WHERE s.kind = 'lista_sin_saltos'",
            ),
        ),
        only="had_none",
    ),
    Mutant(
        "Y322",
        "una operación de un minuto posterior",
        "R20",
        OBJECT,
        (
            (
                "AND div(t.kucoin_time::numeric, 60000000000) = q.minute",
                "AND div(t.kucoin_time::numeric, 60000000000) >= q.minute",
            ),
        ),
        only="had_none and alimento",
    ),
    Mutant(
        "Y323",
        "una operación de otro mercado",
        "R20",
        OBJECT,
        (
            (
                "JOIN market.feed_trades t ON t.market = q.market AND t.symbol",
                "JOIN market.feed_trades t ON t.symbol",
            ),
        ),
        only="had_none and alimento",
    ),
    Mutant(
        "Y324",
        "las operaciones de los días de después",
        "R20",
        OBJECT,
        (
            (
                "WHERE t.recibido >= v_from AND t.recibido < v_from + interval '1 day'",
                "WHERE t.recibido >= v_from",
            ),
        ),
        only="never_pruned",
    ),
    Mutant(
        "Y325",
        "las operaciones de los días de antes",
        "R20",
        OBJECT,
        (
            (
                "WHERE t.recibido >= v_from AND t.recibido < v_from + interval '1 day'",
                "WHERE t.recibido < v_from + interval '1 day'",
            ),
        ),
        only="never_pruned",
    ),
    Mutant(
        "Y326",
        "una vela de otro minuto",
        "R20",
        OBJECT,
        (
            (
                "c.symbol = q.symbol AND c.open_time = q.moment",
                "c.symbol = q.symbol AND c.open_time >= q.moment",
            ),
        ),
        only="had_none and vela",
    ),
    Mutant(
        "Y327",
        "una vela sin volumen",
        "R20",
        OBJECT,
        (("AND c.volume > 0", "AND c.volume >= 0"),),
        only="had_none and vela",
    ),
    Mutant(
        "Y328",
        "una vela del WebSocket sin operaciones",
        "R20",
        OBJECT,
        (
            (
                "AND w.open_time = q.moment AND w.traded",
                "AND w.open_time >= q.moment - interval '1 minute'",
            ),
        ),
        only="had_none and ws",
    ),
    Mutant(
        "Y329",
        "una vela tardía de otro minuto",
        "R20",
        OBJECT,
        (("AND w.open_time = q.moment AND w.volume > 0", "AND w.open_time >= q.moment"),),
        only="had_none and ws_tarde",
    ),
    Mutant(
        "Y330",
        "lo visto tarde de otro minuto",
        "R20",
        OBJECT,
        (("AND l.minute_start = q.moment", "AND l.minute_start >= q.moment"),),
        only="had_none and tarde",
    ),
    Mutant(
        "Y331",
        "los mensajes de otro canal",
        "R20",
        OBJECT,
        (("AND d.channel = 'trade' AND", "AND"),),
        only="had_none",
    ),
    Mutant(
        "Y332",
        "un minuto con su flujo y sin mensajes",
        "R20",
        OBJECT,
        (("AND d.messages > 0", "AND d.messages >= 0"),),
        only="had_none and mensajes",
    ),
    Mutant(
        "Y333",
        "con index_5, cualquier mark del minuto",
        "R20",
        OBJECT,
        (("AND (s.kind = 'index_25'", "AND (s.kind IN ('index_25', 'index_5')"),),
        only="interval",
    ),
    Mutant(
        "Y334",
        "con index_25, solo el mark del instante",
        "R20",
        OBJECT,
        (("AND (s.kind = 'index_25'", "AND (s.kind = 'index_2'"),),
        only="interval",
    ),
    Mutant(
        "Y335",
        "un mark en el extremo de abajo",
        "R20",
        OBJECT,
        (("m.value::numeric < s.low", "m.value::numeric <= s.low"),),
        only="interval",
    ),
    Mutant(
        "Y336",
        "un mark en el extremo de arriba",
        "R20",
        OBJECT,
        (("m.value::numeric > s.high", "m.value::numeric >= s.high"),),
        only="interval",
    ),
    Mutant(
        "Y337",
        "un mark por encima no se mira",
        "R20",
        OBJECT,
        (
            (
                "(m.value::numeric < s.low OR m.value::numeric > s.high)",
                "(m.value::numeric < s.low)",
            ),
        ),
        only="interval",
    ),
    Mutant(
        "Y338",
        "un mark por debajo no se mira",
        "R20",
        OBJECT,
        (
            (
                "(m.value::numeric < s.low OR m.value::numeric > s.high)",
                "(m.value::numeric > s.high)",
            ),
        ),
        only="interval",
    ),
    Mutant(
        "Y339",
        "una tasa prevista",
        "R20",
        OBJECT,
        (("AND f.kind = 'liquidado' AND", "AND"),),
        only="settled_rate",
    ),
    Mutant(
        "Y340",
        "una tasa de otro instante",
        "R20",
        OBJECT,
        (("AND f.funding_time = s.moment AND", "AND f.funding_time >= s.moment AND"),),
        only="settled_rate",
    ),
    Mutant(
        "Y341",
        "una tasa igual a la declarada",
        "R20",
        OBJECT,
        (("AND f.rate <> s.value", "AND f.rate >= s.value"),),
        only="settled_rate",
    ),
    Mutant(
        "Y342",
        "el último hecho, y no el primero",
        "R20",
        OBJECT,
        (("f.moment, f.known, f.source", "f.moment, f.known DESC, f.source"),),
        only="first_fact",
    ),
    Mutant(
        "Y343",
        "cada mirada lo escribe otra vez",
        "R20",
        OBJECT,
        (
            (
                "WHERE o.result_id = f.result_id AND o.supposed = f.kind AND o.moment = f.moment",
                "WHERE false",
            ),
        ),
        only="had_none and tarde",
    ),
    Mutant(
        "Y344",
        "dos a la vez",
        "R20",
        OBJECT,
        (("    PERFORM pg_advisory_xact_lock(9314);\n", ""),),
        only="at_once",
    ),
    Mutant(
        "Y345",
        "con una vista antigua",
        "R20",
        OBJECT,
        (
            (
                "    IF current_setting('transaction_isolation') <> 'read committed' THEN",
                "    IF false THEN",
            ),
        ),
        only="who_looks",
    ),
    Mutant(
        "Y346",
        "sin día",
        "R20",
        OBJECT,
        (("    IF p_day IS NULL THEN", "    IF false THEN"),),
        only="who_looks",
    ),
    Mutant(
        "Y347",
        "el hecho no se guarda entero",
        "R20",
        OBJECT,
        (
            (
                "v_found.fact::text,\n            clock_timestamp()",
                "'{}',\n            clock_timestamp()",
            ),
        ),
        only="had_none and tarde",
    ),
    Mutant(
        "Y348",
        "la alerta no dice qué lo contradice",
        "R20",
        OBJECT,
        (("'hecho', v_found.fact)", "'hecho', NULL)"),),
        only="had_none and tarde",
    ),
    Mutant(
        "Y349",
        "se poda sin mirarlo",
        "R20",
        PRUNE,
        (("    v_objected := market.object_results(p_day);\n", ""),),
        only="never_pruned",
    ),
    Mutant(
        "Y350",
        "una objeción se cambia o se borra",
        "R20",
        drop=("result_objections_solo_insercion",),
        only="who_looks",
    ),
    Mutant(
        "Y351",
        "se vacían las objeciones",
        "R20",
        drop=("result_objections_sin_vaciado",),
        only="who_looks",
    ),
)
KRAKEN_MUTANTS = (
    # KS5: the currency
    Mutant(
        "KS01",
        "cualquier moneda vale en cualquier base",
        "KS5",
        CURRENCY,
        (("NEW.unit IS DISTINCT FROM v_moneda THEN", "false THEN"),),
        only="currency_of_its_base",
    ),
    Mutant(
        "KS02",
        "nadie mira la moneda",
        "KS5",
        drop=("accounts_de_su_moneda",),
        only="currency_of_its_base",
    ),
    Mutant(
        "KS03",
        "la base suelta una reserva en USDT",
        "KS5",
        RELEASE,
        (
            (
                "WHEN 'kraken' THEN 'USD' ELSE",
                "WHEN 'kraken' THEN 'USDT' ELSE",
            ),
        ),
        only="lets_go",
    ),
    # KS6: the parameters
    Mutant(
        "KS10",
        "un conjunto de otra plaza",
        "KS6",
        FOREIGN_SET,
        (("IF v_set IS DISTINCT FROM v_base THEN", "IF false THEN"),),
        only="takes_only",
    ),
    Mutant(
        "KS11",
        "un conjunto que no dice de quién es vale en Kraken",
        "KS6",
        FOREIGN_SET,
        (("'exchange', 'kucoin')", "'exchange', v_base)"),),
        only="takes_only",
    ),
    Mutant(
        "KS12",
        "nadie mira el conjunto",
        "KS6",
        drop=("parameter_sets_de_su_exchange",),
        only="takes_only",
    ),
    # KS3: the candle of a target
    Mutant(
        "KS20",
        "el máximo puede ser la apertura",
        "KS3",
        CANDLE,
        (("v_candle.high > v_price AND v_candle.high > v_candle.open", "v_candle.high > v_price"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS21",
        "el mínimo puede ser la apertura",
        "KS3",
        CANDLE,
        (("v_candle.low < v_price AND v_candle.low < v_candle.open", "v_candle.low < v_price"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS22",
        "una venta se ejecuta en su precio",
        "KS3",
        CANDLE,
        (("WHEN 1 THEN v_candle.high > v_price", "WHEN 1 THEN v_candle.high >= v_price"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS23",
        "una compra se ejecuta en su precio",
        "KS3",
        CANDLE,
        (("ELSE v_candle.low < v_price", "ELSE v_candle.low <= v_price"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS24",
        "con el máximo en la apertura basta",
        "KS3",
        CANDLE,
        (("v_candle.high > v_candle.open", "v_candle.high >= v_candle.open"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS25",
        "con el mínimo en la apertura basta",
        "KS3",
        CANDLE,
        (("v_candle.low < v_candle.open", "v_candle.low <= v_candle.open"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS26",
        "sin vela también vale",
        "KS3",
        CANDLE,
        (("END) IS NOT TRUE THEN", "END) THEN"),),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS27",
        "un lote no mira su vela",
        "KS3",
        drop=("lots_con_su_vela",),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    Mutant(
        "KS28",
        "un componente no mira la vela que nombra",
        "KS3",
        drop=("component_events_con_su_vela",),
        only="candle_executes or without_the_candle or names_no_crossing",
    ),
    # KS1: what is booked keeps the size of its contracts
    Mutant(
        "KS30",
        "la financiación, con los contratos de ahora",
        "KS1",
        WRITE_FUNDING,
        (
            (
                "SELECT (e.request ->> 'multiplier')::numeric INTO v_multiplier",
                "SELECT 10 * (e.request ->> 'multiplier')::numeric INTO v_multiplier",
            ),
        ),
        only="fraction and salida",
    ),
)
GROUPS = {
    "kraken": KRAKEN_MUTANTS,
    "estado": MUTANTS,
    "vidas": LIFE_MUTANTS,
    "asiento": ASIENTO_MUTANTS,
    "reglas": RULE_MUTANTS,
    "componentes": COMPONENT_MUTANTS,
    "sucesos": EVENT_MUTANTS,
    "procesos": PROCESS_MUTANTS,
    "actuaciones": ACTION_MUTANTS,
    "comisiones": FEE_MUTANTS,
    "recorrido": PATH_MUTANTS,
    "silencios": QUIET_MUTANTS,
    "supuestos": SUPPOSED_MUTANTS,
    "renuncia": WAIVER_MUTANTS,
    "declaraciones": DECLARED_MUTANTS,
    "objeciones": OBJECTED_MUTANTS,
}


def _triggers(conn: Any) -> Named:
    rows = conn.execute(
        "SELECT t.tgname, n.nspname || '.' || c.relname, pg_get_triggerdef(t.oid)"
        " FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname || '.' || c.relname = ANY(%s) AND t.tgname = ANY(%s)",
        ([*RISK_TABLES, *PROCESS_INSERT_ONLY, *BOOKED, "ledger.accounts"], list(TRIGGERS)),
    ).fetchall()
    # ``ops.events`` and ``ledger.events`` have triggers of the same name: of what is booked,
    # only its own
    return {
        str(name): (str(table), str(definition))
        for name, table, definition in rows
        if table != "ledger.events" or name == BOOKED[table]
    }


def _keys(conn: Any) -> Named:
    rows = conn.execute(
        "SELECT CASE WHEN c.condeferred THEN c.confrelid::regclass::text ELSE c.conname END,"
        " c.conname, pg_get_constraintdef(c.oid) FROM pg_constraint c"
        " WHERE c.conrelid = %s::regclass AND (c.condeferred OR c.conname = ANY(%s))",
        (".".join(COMPONENT_EVENTS), list(ROW_RULES)),
    ).fetchall()
    return {str(table): (str(name), str(definition)) for table, name, definition in rows}


def _state(conn: Any) -> State:
    return tuple(_function(conn, name) for name in FUNCTIONS), _triggers(conn), _keys(conn)


def _apply(conn: Any, mutant: Mutant) -> None:
    if mutant.function is not None:
        text = _function(conn, mutant.function)
        for old, new in mutant.changes:
            if text.count(old) != 1:
                raise RuntimeError(f"mutante {mutant.number}: un texto no aparece una sola vez")
            text = text.replace(old, new)
        conn.execute(text)
    present = _triggers(conn)
    for name in mutant.drop:
        conn.execute(f"DROP TRIGGER {name} ON {present[name][0]}")
    keys = _keys(conn)
    for table in mutant.keys:
        conn.execute(f"ALTER TABLE {'.'.join(COMPONENT_EVENTS)} DROP CONSTRAINT {keys[table][0]}")


def _strangers(table: str, definition: str) -> str:
    """The rows of the events that a key or a rule would refuse: those its mutant let in."""
    if definition.startswith("CHECK"):
        return f"NOT ({definition.removeprefix('CHECK ')})"
    columns = definition.split("(", 1)[1].split(")", 1)[0].split(", ")
    ours, theirs = (", ".join(f"{alias}.{column}" for column in columns) for alias in "er")
    events = ".".join(COMPONENT_EVENTS)
    if definition.startswith("UNIQUE"):
        return (
            f"EXISTS (SELECT 1 FROM {events} r"  # noqa: S608
            f" WHERE ({theirs}) = ({ours}) AND r.ctid < e.ctid)"
        )
    return (
        f"({ours}) IS NOT NULL AND NOT EXISTS"  # noqa: S608
        f" (SELECT 1 FROM {table} r WHERE ({theirs}) = ({ours}))"
    )


def _put_back(conn: Any, table: str, name: str, definition: str) -> None:
    """A key or a rule, without the rows that its mutant let in: they are of nobody else."""
    events = ".".join(COMPONENT_EVENTS)
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")  # nobody deletes them
        conn.execute(f"DELETE FROM {events} e WHERE {_strangers(table, definition)}")  # noqa: S608
        conn.execute(f"ALTER TABLE {events} ADD CONSTRAINT {name} {definition}")


def _restore(conn: Any, original: State) -> None:
    functions, triggers, keys = original
    for definition in functions:
        conn.execute(definition)
    present = _triggers(conn)
    for name, (_, definition) in triggers.items():
        if name not in present:
            conn.execute(definition)
    left = _keys(conn)
    for table, (name, definition) in keys.items():
        if table not in left:
            _put_back(conn, table, name, definition)
    if _state(conn) != original:
        raise RuntimeError("la base no ha vuelto a su definición original")


def _run(destino: str, only: str = "", tests: str = TESTS["estado"]) -> Run:
    """pytest on the tests of a group, against ``destino``, with the plugin of the causes."""
    handle, name = tempfile.mkstemp(prefix="kbot-causas-", suffix=".jsonl")
    os.close(handle)
    written = Path(name)
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        KBOT_TEST_DB="1",
        KBOT_PGHOST=destino,
        KBOT_CAUSAS=name,
    )
    try:
        done = subprocess.run(
            [*PYTEST, "-p", base.PLUGIN, tests, *(["-k", only] if only else [])],
            cwd=REPO,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
        )
        return done.returncode, done.stdout, base.read_failures(written)
    finally:
        written.unlink(missing_ok=True)


def measure(
    destino: str,
    mutants: tuple[Mutant, ...] = MUTANTS,
    run: Callable[..., Run] = _run,
    connect: Callable[[str], Any] = _connect,
) -> list[tuple[str, str]]:
    plain = classify(run(destino), "R0")  # no failure is expected, so no rule
    if plain.outcome != "ESCAPA":
        detail = plain.detail or ", ".join(plain.rules)
        return [("ERROR", f"sin mutante: {plain.outcome}: {detail}")]
    lines = [("BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones")]
    with connect(destino) as conn:
        original = _state(conn)
        if set(original[1]) != set(TRIGGERS) or set(original[2]) != set(KEYS):
            return [
                ("ERROR", f"faltan disparadores o claves: {sorted({**original[1], **original[2]})}")
            ]
        for mutant in mutants:
            try:
                _apply(conn, mutant)
                chosen = (mutant.only,) if mutant.only else ()
                found = classify(run(destino, *chosen), mutant.rule)
            finally:
                _restore(conn, original)
            label = f"{mutant.number} ({mutant.name}, {mutant.rule})"
            if found.outcome == "ESCAPA":
                lines.append(("VIVO", f"{label}: las pruebas pasan"))
            elif found.outcome in ("CAZADO", "OTRA_REGLA"):
                rules = ", ".join(found.rules)
                lines.append((found.outcome, f"{label}: {rules}, {found.detail}"))
            else:
                lines.append(("ERROR", f"{label}: {found.detail}"))
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--destino", default="", help="the host of the database of the tests")
    parser.add_argument("--grupo", choices=sorted(GROUPS), default="estado")
    parser.add_argument(
        "--parte", type=_part, default=(1, 1), help="i/n: the i-th of n parts of the group"
    )
    args = parser.parse_args(argv)
    if os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    if not args.destino.strip():
        print("NO SE MIDE  falta --destino: no se toma ningún servidor por defecto")
        return 2
    print(f"destino: host={args.destino} base={DATABASE}")
    try:
        i, n = args.parte
        mutants = GROUPS[args.grupo][i - 1 :: n]
        lines = measure(args.destino, mutants, partial(_run, tests=TESTS[args.grupo]))
    except (psycopg.Error, RuntimeError) as error:
        print(f"ERROR   {type(error).__name__}: {error}")
        return 2
    for verdict, text in lines:
        print(f"{verdict:<10} {text}")
    by_verdict: dict[str, list[str]] = {}
    for verdict, text in lines[1:]:
        by_verdict.setdefault(verdict, []).append(text.split(" ", 1)[0])
    summary = "; ".join(f"{v} {', '.join(n)}" for v, n in sorted(by_verdict.items()))
    print(f"RESUMEN {lines[0][1]}; {summary or 'ningún mutante'}")
    verdicts = {verdict for verdict, _ in lines}
    if "ERROR" in verdicts:
        return 2
    return 1 if verdicts & {"VIVO", "OTRA_REGLA"} else 0


if __name__ == "__main__":
    sys.exit(main())
