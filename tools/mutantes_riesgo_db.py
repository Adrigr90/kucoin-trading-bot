"""Mutation testing of the layer of the risk in PostgreSQL (02 §7.5.13; F5-E5a).

Each mutant changes what the ``0009`` installed in the database of the tests (one of its
functions, by one or more replacements, or drops some of its triggers), runs
``tests/db/test_riesgo_db.py`` with the plugin ``tools/mutantes_causas.py``, and puts back what
it changed, also when the run fails or is stopped; then it checks that every definition it
touched is the original again.

A run is classified as in ``tools/mutantes_resultados_db.py``: a mutant is caught only when
every cause of every failure is an ``AssertionError`` that names rules R and the rule of the
mutant is among them; caught by other rules only, it is ``OTRA_REGLA``; any other end measures
nothing (``ERROR``, and the tool ends with 2). The run without a mutant must be whole and pass.

What no mutant measures: ``claim_events`` checks each event again after taking its row, because
its query may have read before the last claim was committed. Without that second check only a
race fails, and a race does not fail every time.

It runs only against a database said to be the one of the tests: ``KBOT_TEST_DB=1`` and the
host given with ``--destino``; it never takes a host by default. Usage, in the CI (never while
other tests use that database)::

    KBOT_TEST_DB=1 python -m tools.mutantes_riesgo_db --destino /var/run/postgresql
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from tools import mutantes_riesgo as base
from tools.grant_policy import RISK_TABLES
from tools.mutantes_ledger_db import DATABASE, PYTEST, _connect, _function
from tools.mutantes_resultados_db import Run, classify

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "migrations" / "versions" / "0009_riesgo.sql"
TESTS = "tests/db/test_riesgo_db.py"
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
)
ROW_TRIGGERS = tuple(f"{t.split('.')[1]}_solo_insercion" for t in RISK_TABLES)
TRUNCATE_TRIGGERS = tuple(f"{t.split('.')[1]}_sin_vaciado" for t in RISK_TABLES)
TRIGGERS = (*ROW_TRIGGERS, *TRUNCATE_TRIGGERS)

# what the base looks like to the tool: the functions, and each trigger with its table
State = tuple[tuple[str, ...], dict[str, tuple[str, str]]]
Changes = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Mutant:
    number: str
    name: str
    rule: str  # the rule R of the tests that must catch it
    function: str | None = None  # a function changed by these replacements, each found once,
    changes: Changes = ()
    drop: tuple[str, ...] = ()  # or triggers dropped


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
        "        WHEN p_kind IN ('watchdog', 'parametros') THEN ARRAY['riesgo']",
        "        WHEN p_kind IN ('watchdog', 'parametros') THEN ARRAY['riesgo', 'watchdog']",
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
        "la pausa del propietario como parada de un servicio",
        "R13",
        SET_HALT,
        "    IF p_kind IS NULL OR p_kind NOT IN ('watchdog', 'parametros') THEN",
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
)


def _triggers(conn: Any) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        "SELECT t.tgname, n.nspname || '.' || c.relname, pg_get_triggerdef(t.oid)"
        " FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE n.nspname || '.' || c.relname = ANY(%s) AND t.tgname = ANY(%s)",
        (list(RISK_TABLES), list(TRIGGERS)),
    ).fetchall()
    return {str(name): (str(table), str(definition)) for name, table, definition in rows}


def _state(conn: Any) -> State:
    return tuple(_function(conn, name) for name in FUNCTIONS), _triggers(conn)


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


def _restore(conn: Any, original: State) -> None:
    functions, triggers = original
    for definition in functions:
        conn.execute(definition)
    present = _triggers(conn)
    for name, (_, definition) in triggers.items():
        if name not in present:
            conn.execute(definition)
    if _state(conn) != original:
        raise RuntimeError("la base no ha vuelto a su definición original")


def _run(destino: str) -> Run:
    """pytest on the tests of the layer, against ``destino``, with the plugin of the causes."""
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
            [*PYTEST, "-p", base.PLUGIN, TESTS],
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
    run: Callable[[str], Run] = _run,
    connect: Callable[[str], Any] = _connect,
) -> list[tuple[str, str]]:
    plain = classify(run(destino), "R0")  # no failure is expected, so no rule
    if plain.outcome != "ESCAPA":
        detail = plain.detail or ", ".join(plain.rules)
        return [("ERROR", f"sin mutante: {plain.outcome}: {detail}")]
    lines = [("BIEN", "sin mutante: las pruebas pasan, enteras y sin omisiones")]
    with connect(destino) as conn:
        original = _state(conn)
        if set(original[1]) != set(TRIGGERS):
            return [("ERROR", f"faltan disparadores: {sorted(original[1])}")]
        for mutant in mutants:
            try:
                _apply(conn, mutant)
                found = classify(run(destino), mutant.rule)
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
    args = parser.parse_args(argv)
    if os.environ.get("KBOT_TEST_DB") != "1":
        print("NO SE MIDE  falta KBOT_TEST_DB=1: no es la base de las pruebas")
        return 2
    if not args.destino.strip():
        print("NO SE MIDE  falta --destino: no se toma ningún servidor por defecto")
        return 2
    print(f"destino: host={args.destino} base={DATABASE}")
    try:
        lines = measure(args.destino)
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
