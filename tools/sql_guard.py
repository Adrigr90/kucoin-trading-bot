"""Whitelist analyzer for every SQL statement that reaches the database (spec 02 §9, B20).

It parses the SQL with the real PostgreSQL 18 grammar (pglast) and accepts only the
statement kinds and options listed here. Anything else fails the CI. A later phase that
needs a new kind of statement (for example SECURITY DEFINER functions) must add it here,
with its own checks, in a reviewed change.

Usage: ``python -m tools.sql_guard`` from the repository root.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pglast import ast as pg
from pglast import parse_sql
from pglast.enums import (
    A_Expr_Kind,
    AlterTableType,
    ConstrType,
    DropBehavior,
    GrantTargetType,
    ObjectType,
    PartitionStrategy,
    RoleSpecType,
    RoleStmtType,
    VariableSetKind,
)
from pglast.parser import ParseError, parse_plpgsql_json
from pglast.stream import RawStream

from kbot.db import roles
from tools import grant_policy
from tools.grant_policy import ALLOWED_GRANTS, DROPPED_GRANTS, Grant, section_9_conflict

REPO = Path(__file__).resolve().parents[1]

DATABASE = roles.DATABASE
PROJECT_SCHEMAS = roles.SCHEMAS
LOGIN_ROLES = frozenset(roles.LOGIN_ROLES)
PROJECT_ROLES = frozenset(roles.PROJECT_ROLES)

ROLE_OPTIONS = frozenset({"canlogin", "password", "connectionlimit"})
ROLE_SETTINGS = frozenset({"statement_timeout", "transaction_timeout"})
GRANTABLE_SYSTEM_ROLES = {"pg_read_all_data": frozenset({roles.BACKUP})}
DATABASE_PRIVILEGES = frozenset({"connect"})
SCHEMA_PRIVILEGES = grant_policy.SCHEMA_PRIVILEGES
# Services never get UPDATE or DELETE directly (02 §8); changes go through functions.
TABLE_PRIVILEGES = grant_policy.TABLE_PRIVILEGES
# F5-E1b: the rules of the templates, loaded by migration 0006 (02 §5.8.6).
INSERT_TARGETS = frozenset(
    {("config", "risk_limits"), ("ledger", "template_rules"), ("config", "strategy_versions")}
)

# Table definitions: what a CREATE TABLE may contain. Anything else is rejected until a
# reviewed change adds it.
COLUMN_TYPES = frozenset(
    {"int2", "int4", "int8", "numeric", "text", "bool", "timestamptz", "date", "uuid", "jsonb"}
)
# F5-E1b: || builds the canonical key of a ledger account in its CHECK (02 §5.8.6).
EXPRESSION_OPERATORS = frozenset({"=", "<>", "<", ">", "<=", ">=", "~", "+", "-", "*", "/", "||"})
EXPRESSION_KINDS = frozenset(
    {
        A_Expr_Kind.AEXPR_OP,
        A_Expr_Kind.AEXPR_IN,
        A_Expr_Kind.AEXPR_BETWEEN,
        A_Expr_Kind.AEXPR_NOT_BETWEEN,
    }
)
# The only function a DEFAULT may call. It is volatile but has no side effects; CHECK
# constraints may call no function at all.
# and, since F5-E7a (02 §7.8.6), the turn of the account
DEFAULT_FUNCTIONS = frozenset({"clock_timestamp", "trading.this_turn", "trading.next_turn"})
# Foreign key actions: NO ACTION and RESTRICT. Cascades would change rows behind the
# insert-only rules of the ledger and the audit trail (02 §0, rule 2).
FOREIGN_KEY_ACTIONS = frozenset({"a", "r"})
TABLE_OPTIONS = (
    "inhRelations",
    "partbound",
    "ofTypename",
    "options",
    "tablespacename",
    "accessMethod",
    "if_not_exists",
)
COLUMN_OPTIONS = ("collClause", "compression", "storage_name", "fdwoptions", "raw_default")
INDEX_OPTIONS = ("options", "indexspace", "indexname", "including", "without_overlaps")

# Phase 2, stage E3 (02 §3.9): the twelve market tables partitioned by UTC day, the one
# migration that rebuilds them from 0002 and the three SECURITY DEFINER functions.
PARTITIONED_TABLES = frozenset(
    name.split(".", 1)[1]
    for name in (
        *grant_policy.PARTITIONED_TABLES,
        *grant_policy.FEED_PARTITIONED,
        grant_policy.FEED_TURNS,  # 02 §7.8.6
    )
)
REBUILD_MIGRATION = "migrations/versions/0003_particiones.sql"
# F5-E2b (02 §7.2.9): the one migration that widens the closed lists of the ledger, the kinds
# of event and the templates, by replacing their CHECK with the same name.
WIDEN_MIGRATION = "migrations/versions/0007_resultados.sql"
# F5-K1b (02 §7.10.6): and the one that adds where the mark and the index of Kraken come from.
KRAKEN_MIGRATION = "migrations/versions/0011_kraken.sql"
CheckNames = frozenset[tuple[str, str, str]]
WIDENED_CHECKS: Mapping[str, CheckNames] = {
    WIDEN_MIGRATION: frozenset(
        {("ledger", "events", "events_kind_check"), ("ledger", "journal", "journal_template_check")}
    ),
    KRAKEN_MIGRATION: frozenset(
        {
            ("market", "candles", "candles_evidence_check"),
            ("market", "candles", "candles_check1"),
        }
    ),
    grant_policy.KRAKEN_SIM_MIGRATION: frozenset(
        {("ledger", "accounts", "accounts_asset_check"), ("ledger", "accounts", "accounts_check")}
    ),
    # F5-E7a (02 §7.8.6): the holds of the feed, which may be of no interest
    grant_policy.SIMULADO: frozenset({("market", "feed_holds", "feed_holds_check")}),
}
# The only columns that a migration adds to a table that already is, always empty in the rows
# that it has (no NOT NULL and no DEFAULT), each with the CHECK that closes it.
ADDED_COLUMNS: Mapping[str, Mapping[tuple[str, str], tuple[str, str]]] = {
    KRAKEN_MIGRATION: {
        ("market", "funding_rates"): ("origen", "funding_rates_origen_check"),
        ("market", "feed_marks"): ("hora_ns", "feed_marks_hora_ns_check"),
    }
}
# The one row that a migration writes from something that is not a constant, as the parser
# prints it: the exchange of the database, by its name (02 §7.10.3).
ONLY_ROW: Mapping[str, str] = {
    KRAKEN_MIGRATION: (
        "INSERT INTO market.exchange (name, book_levels)"
        " SELECT CASE WHEN current_database() = 'kbot_kraken' THEN 'kraken' ELSE 'kucoin' END,"
        " CASE WHEN current_database() = 'kbot_kraken' THEN 10 ELSE 50 END"
    )
}
# And the turn of each row of an account (F5-E7a, 02 §7.8.6), whose default is a function: the
# column that its migration adds to each of these tables, and to no other.
TURN_COLUMNS: Mapping[str, frozenset[tuple[str, str, str]]] = {
    grant_policy.SIMULADO: frozenset(
        (*name.split(".", 1), "turn") for name in grant_policy.WITH_TURN
    ),
}
# The views that a migration creates, whole: the SHA-256 of the text of each statement. A view reads
# with the rights of its owner, so nothing of it is validated by parts.
VIEWS: Mapping[str, Mapping[str, str]] = {
    "migrations/versions/0013_simulado.sql": {
        "trading.trade_journal": "f4c74370721180fd1729607c106a31403dd36952c8382d67fb7ffae37f04866a"
    },
}
ACCESS_EXCLUSIVE = 8  # LockStmt.mode of IN ACCESS EXCLUSIVE MODE
# F5-E3b (02 §7.3): the one migration that creates indexes, those of the feed: the batch of
# each row (its counts and the reader of a replay), one valid book a second (F5E3-01) and one
# answer to each alta (F5E3B-04). The WHERE is one boolean column or, written out, the one
# condition of the answers.
FEED_MIGRATION = "migrations/versions/0008_alimento.sql"
Indexes = Mapping[tuple[str, str], tuple[tuple[str, ...], bool, str | None]]
FEED_INDEXES: Indexes = {
    ("feed_trades", "feed_trades_lote"): (("batch_id",), False, None),
    ("feed_trades", "feed_trades_adelantadas"): (("market", "symbol"), False, "adelantada"),
    ("feed_marks", "feed_marks_lote"): (("batch_id",), False, None),
    ("feed_books", "feed_books_lote"): (("batch_id",), False, None),
    ("feed_proofs", "feed_proofs_lote"): (("batch_id",), False, None),
    ("feed_disconnections", "feed_disconnections_lote"): (("batch_id",), False, None),
    ("feed_coverage", "feed_coverage_lote"): (("batch_id",), False, None),
    ("feed_batches", "feed_batches_marca"): (("hasta", "batch_id"), False, None),
    ("feed_books", "feed_books_un_valido_por_segundo"): (
        ("market", "symbol", "depth", "segundo"),
        True,
        "valid",
    ),
    ("feed_coverage", "feed_coverage_una_respuesta"): (
        ("interest_id",),
        True,
        "kind IN ('abierta', 'imposible')",
    ),
}
# F5-E5a (02 §7.5.15): the last trade and the last mark of a contract by their reception, which
# the snapshot reads at every evaluation. F5-E5b (02 §7.5.17): the coverages of an instrument
# and the batches with a lost interval, for the reference price of the bridge; and the marks by
# their time, which is a text, as the number that it says: the one index on an expression.
RISK_MIGRATION = "migrations/versions/0009_riesgo.sql"
# F5-E2d (02 §7.6.4): a trade received more than five minutes after its time.
ATRASADA = (
    "CAST(kucoin_time AS numeric)"
    " < (EXTRACT(EPOCH FROM recibido - CAST('1970-01-01 00:00:00+00' AS timestamptz)) - 300)"
    " * 1000000000"
)
RISK_INDEXES: Indexes = {
    ("feed_trades", "feed_trades_recibido"): (("market", "symbol", "recibido"), False, None),
    ("feed_trades", "feed_trades_atrasadas"): (("market", "symbol"), False, ATRASADA),
    ("feed_marks", "feed_marks_recibido"): (("symbol", "recibido"), False, None),
    ("feed_marks", "feed_marks_progreso"): (
        ("symbol", "CAST(kucoin_time AS numeric)", "recibido"),
        False,
        None,
    ),
    ("feed_coverage", "feed_coverage_par"): (("market", "symbol"), False, None),
    ("feed_batches", "feed_batches_perdidos"): (("lost_to",), False, "lost_from IS NOT NULL"),
}
INDEXES: Mapping[str, Indexes] = {FEED_MIGRATION: FEED_INDEXES, RISK_MIGRATION: RISK_INDEXES}
# F5-E3b (02 §7.3.4): the rows of a batch enter before the row of their batch, in the same
# transaction, so their foreign key to it is checked at the commit.
DEFERRED_REFERENCE = ("market", "feed_batches")
# F5-E5a (02 §7.5.7): what a component is made of enters before its lots and its fundings, and
# the commit refuses it if one of them is missing.
DEFERRED_KEYS: Mapping[tuple[str, str], frozenset[tuple[str, str]]] = {
    ("trading", "component_events"): frozenset(
        {("trading", "lots"), ("trading", "funding_bookings")}
    ),
}
# Functions a CHECK may call, each with a constant first argument from its set: enough to
# align a timestamp to the UTC minute, and all immutable.
CHECK_CALLS: Mapping[tuple[str, ...], frozenset[str]] = {
    ("date_trunc",): frozenset({"second", "minute", "day"}),
    ("pg_catalog", "timezone"): frozenset({"UTC"}),
}
# F5-C2: the only generated column, stored: feed_trades.adelantada, KuCoin's time against the
# reading's (F5E3C2-14). It may also take the epoch of an interval, immutable.
GENERATED_COLUMNS = frozenset({("market", "feed_trades", "adelantada")})
GENERATED_CALLS: Mapping[tuple[str, ...], frozenset[str]] = {
    **CHECK_CALLS,
    ("pg_catalog", "extract"): frozenset({"epoch"}),
}
# F5-E1b: functions a CHECK may call with one plain column, immutable: the scale of an
# amount of the ledger, at most 18 decimals (02 §5.8.6).
COLUMN_CALLS = frozenset({"min_scale"})
DEFINER_FUNCTIONS = frozenset(grant_policy.DEFINER_FUNCTIONS)
# By the schema of the function: those of the ledger also read the paper accounts (F5-E1b).
DEFINER_SETTINGS = {
    "market": {
        "search_path": ("market", "pg_temp"),
        "timezone": ("UTC",),
        "lock_timeout": ("5s",),
    },
    "ledger": {
        "search_path": ("ledger", "trading", "pg_temp"),
        "timezone": ("UTC",),
        "lock_timeout": ("5s",),
    },
    # F5-E2b: the results of the simulator, which read the ledger (02 §7.2.9).
    "trading": {
        "search_path": ("trading", "ledger", "pg_temp"),
        "timezone": ("UTC",),
        "lock_timeout": ("5s",),
    },
    # F5-E5a: the persistent events and the halts (02 §7.5.9 and §7.5.10).
    "ops": {
        "search_path": ("ops", "trading", "pg_temp"),
        "timezone": ("UTC",),
        "lock_timeout": ("5s",),
    },
}
# The only statements a SECURITY DEFINER function may build, always with format() and its
# %I and %L: create a day's partition, seal it, count it, detach it and drop it.
DYNAMIC_TEMPLATES = frozenset(
    {
        "CREATE TABLE market.%I PARTITION OF market.%I FOR VALUES FROM (%L) TO (%L)",
        "ALTER TABLE market.%I ADD CONSTRAINT %I CHECK (false) NOT VALID",
        "SELECT count(*) FROM market.%I",
        "ALTER TABLE market.%I DETACH PARTITION market.%I",
        "DROP TABLE market.%I",
    }
)


def _schema_table(name: str) -> tuple[str, str]:
    schema, table = name.split(".", 1)
    return schema, table


# Static statements of those functions: reads, and their own bookkeeping rows.
DEFINER_INSERTS = frozenset(
    {
        ("market", "archive_seals"),
        ("market", "archive_retirements"),
        # E4c-4b (02 §13.1, point 4): the proof and its row, the copies and the intentions.
        ("market", "archive_proofs"),
        ("market", "archive_generation_states"),
        ("market", "backup_runs"),
        ("market", "backup_run_ends"),
        ("market", "day_copy_deletions"),
        ("market", "day_copy_deletion_ends"),
        # F5-E1b (02 §5.8.6): ledger.post_event writes the event and its group.
        ("ledger", "events"),
        ("ledger", "journal"),
        ("ledger", "postings"),
        ("ledger", "accounts"),
        ("ledger", "closures"),
        # F5-E2b (02 §7.2.9): the results, their evidence, their events and classifications.
        *(tuple(name.split(".", 1)) for name in grant_policy.SIM_TABLES),
        # F5-E3b (02 §7.3.3 and §7.3.7): the interest and the holds.
        ("market", "feed_interest"),
        ("market", "feed_holds"),
        # F5-E5a (02 §7.5.3): the layer of the risk.
        *(tuple(name.split(".", 1)) for name in grant_policy.RISK_TABLES),
    }
)
# F5-E6a (02 §7.7): what the processes keep; and the only two tables with an UPDATE.
DEFINER_INSERTS |= frozenset(_schema_table(name) for name in grant_policy.PROCESS_TABLES)
DEFINER_UPDATES = frozenset(_schema_table(name) for name in grant_policy.PROCESS_UPDATED)
# F5-E7a (02 §7.8): the turns of an account, and the account.
DEFINER_INSERTS |= frozenset(
    _schema_table(name) for name in (*grant_policy.TURN_TABLES, "trading.paper_accounts")
)
DEFINER_UPDATES |= frozenset(_schema_table(name) for name in grant_policy.TURN_UPDATED)
# The advisory locks a SECURITY DEFINER function may take, always of transaction: exclusive,
# and shared since E4c-4b (the lock of the external copy and the one of the day copies).
ADVISORY_LOCKS = frozenset({"pg_advisory_xact_lock", "pg_advisory_xact_lock_shared"})
# F5-E5a (02 §7.5.2): the form of two int4 is of the paper accounts, and only this function
# takes it.
ACCOUNT_LOCK_FUNCTION = grant_policy.LOCK_ACCOUNT
# The bits of CreateTrigStmt (PostgreSQL's TRIGGER_TYPE_*).
BEFORE, AFTER = 1 << 1, 0
INSERT, DELETE, UPDATE, TRUNCATE = 1 << 2, 1 << 3, 1 << 4, 1 << 5


# The triggers that a migration drops, with the function that they ran.
DROPPED_TRIGGERS: Mapping[tuple[str, str, str], str] = {
    ("trading", "paper_accounts", "paper_accounts_de_su_exchange"): (
        grant_policy.KRAKEN_SIM_MIGRATION
    ),
}


@dataclass(frozen=True)
class TriggerSpec:
    function: str
    timing: int
    events: int
    row: bool
    deferred: bool = False  # a CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED


# E4c-4b: the trigger that keeps the row elegible_para_exclusion_backup for the generations
# with their proof (02 §13.1, point 4, point 3). F5-E1b (02 §5.8.6): the ledger and the paper
# accounts are insert-only, a posting to a closed account is rejected, and every part of a
# group queues the deferred check of its whole group (F5E1-14).
TRIGGERS: dict[tuple[str, str, str], TriggerSpec] = {
    ("market", "archive_generation_states", "archive_generation_states_prueba"): TriggerSpec(
        grant_policy.REQUIRE_PROOF, BEFORE, INSERT, row=True
    ),
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_solo_insercion"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
        )
        for name in grant_policy.LEDGER_INSERT_ONLY
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_sin_vaciado"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
        )
        for name in grant_policy.LEDGER_INSERT_ONLY
    },
    # F5-E2b (02 §7.2.9): the results are insert-only, and each event has one result of its
    # position.
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_solo_insercion"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
        )
        for name in grant_policy.SIM_TABLES
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_sin_vaciado"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
        )
        for name in grant_policy.SIM_TABLES
    },
    ("trading", "sim_result_events", "sim_result_events_dueno"): TriggerSpec(
        grant_policy.CHECK_RESULT_EVENT, BEFORE, INSERT, row=True
    ),
    # F5-E5a (02 §7.5.3): the layer of the risk is insert-only.
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_solo_insercion"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
        )
        for name in grant_policy.RISK_TABLES
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_sin_vaciado"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
        )
        for name in grant_policy.RISK_TABLES
    },
    # F5-E6a (02 §7.7): what the processes keep, but the two rows that are updated in place;
    # and what is booked, which leaves the account half settled in its own transaction.
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_solo_insercion"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
        )
        for name in grant_policy.PROCESS_INSERT_ONLY
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_sin_vaciado"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
        )
        for name in grant_policy.PROCESS_INSERT_ONLY
    },
    # F5-K1b (02 §7.10.3): the exchange of the database never changes, and only KuCoin's has
    # accounts.
    ("market", "exchange", "exchange_solo_insercion"): TriggerSpec(
        grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
    ),
    ("market", "exchange", "exchange_sin_vaciado"): TriggerSpec(
        grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
    ),
    ("trading", "paper_accounts", "paper_accounts_de_su_exchange"): TriggerSpec(
        grant_policy.REJECT_FOREIGN_ACCOUNT, BEFORE, INSERT, row=True
    ),
    ("ledger", "accounts", "accounts_de_su_moneda"): TriggerSpec(
        grant_policy.CHECK_CURRENCY, BEFORE, INSERT, row=True
    ),
    ("trading", "parameter_sets", "parameter_sets_de_su_exchange"): TriggerSpec(
        grant_policy.REJECT_FOREIGN_PARAMETERS, BEFORE, INSERT, row=True
    ),
    ("trading", "lots", "lots_con_su_vela"): TriggerSpec(
        grant_policy.CHECK_TARGET_CANDLE, BEFORE, INSERT, row=True
    ),
    ("trading", "component_events", "component_events_con_su_vela"): TriggerSpec(
        grant_policy.CHECK_TARGET_CANDLE, BEFORE, INSERT, row=True
    ),
    # F5-E7a (02 §7.8.6): so is what was done in each turn, and each step of a life is noted
    ("market", "feed_turns", "feed_turns_solo_insercion"): TriggerSpec(
        grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
    ),
    ("market", "feed_turns", "feed_turns_sin_vaciado"): TriggerSpec(
        grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
    ),
    ("trading", "life_steps", "life_steps_turno"): TriggerSpec(
        grant_policy.NOTE_STEP, AFTER, INSERT | UPDATE, row=True
    ),
    ("ledger", "events", "events_a_medias"): TriggerSpec(
        grant_policy.AFTER_BOOKING, AFTER, INSERT, row=True
    ),
    ("trading", "lots", "lots_a_medias"): TriggerSpec(
        grant_policy.AFTER_BOOKING, AFTER, INSERT, row=True
    ),
    # F5-E3b (02 §7.3.4): the feed is insert-only, and each batch is whole: its rows enter
    # before its row, which counts and bounds them.
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_solo_insercion"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, UPDATE | DELETE, row=True
        )
        for name in grant_policy.FEED_TABLES
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_sin_vaciado"): TriggerSpec(
            grant_policy.FORBID_CHANGE, BEFORE, TRUNCATE, row=False
        )
        for name in grant_policy.FEED_TABLES
    },
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_lote_abierto"): TriggerSpec(
            grant_policy.CHECK_FEED_ROW, BEFORE, INSERT, row=True
        )
        for name in grant_policy.FEED_BATCH_ROWS
    },
    ("market", "feed_batches", "feed_batches_cierre"): TriggerSpec(
        grant_policy.CHECK_FEED_BATCH, BEFORE, INSERT, row=True
    ),
    ("market", "feed_coverage", "feed_coverage_respuesta"): TriggerSpec(
        grant_policy.CHECK_FEED_COVERAGE, BEFORE, INSERT, row=True
    ),
    ("market", "feed_rest_checks", "feed_rest_checks_contraste"): TriggerSpec(
        grant_policy.CHECK_FEED_REST_CHECK, BEFORE, INSERT, row=True
    ),
    ("ledger", "postings", "postings_cuenta_cerrada"): TriggerSpec(
        grant_policy.REJECT_CLOSED, BEFORE, INSERT, row=True
    ),
    **{
        (*_schema_table(name), f"{_schema_table(name)[1]}_grupo"): TriggerSpec(
            grant_policy.CHECK_GROUP, AFTER, INSERT, row=True, deferred=True
        )
        for name in grant_policy.LEDGER_GROUP_PARTS
    },
    # F5-E5a (02 §7.5.6 and §7.5.7): what a transaction must leave true at its commit.
    **{
        ("trading", table, f"{table}_{suffix}"): TriggerSpec(
            function, AFTER, INSERT, row=True, deferred=True
        )
        for table, suffix, function in (
            ("risk_reservations", "exclusion", grant_policy.CHECK_EXCLUSION),
            ("paper_positions", "exclusion", grant_policy.CHECK_EXCLUSION),
            ("risk_decisions", "una_respuesta", grant_policy.CHECK_ONE_ANSWER),
            ("intent_refusals", "una_respuesta", grant_policy.CHECK_ONE_ANSWER),
            ("close_reservations", "pendiente", grant_policy.CHECK_PENDING_CLOSE),
            ("position_states", "pendiente", grant_policy.CHECK_PENDING_CLOSE),
            ("paper_positions", "stop", grant_policy.CHECK_POSITION_STOP),
            ("consumptions", "viva", grant_policy.CHECK_CONSUMED_ALIVE),
            ("life_releases", "sin_vida", grant_policy.CHECK_RELEASED),
        )
    },
}
# Column types of the regprocedure signature, as PostgreSQL writes them.
SIGNATURE_TYPES = {
    "int8": "bigint",
    "int4": "integer",
    "int2": "smallint",
    "bool": "boolean",
    "timestamptz": "timestamp with time zone",
}
# Closed validation (review of E3a, E3a-01): a SECURITY DEFINER function is accepted only
# with one of the bodies approved in this file, which the CI also compares with the live
# catalog (tests/db/test_security_definer.py). A new body is a reviewed change of it.
APPROVED_BODIES = REPO / "sql" / "security_definer_catalog.json"
# The approved bodies of the functions that a later migration dropped, made again or wrote with
# another body (grant_policy.DROPPED_FUNCTIONS, .REMADE_FUNCTIONS and .REPLACED_FUNCTIONS): they
# are not in the live catalog, and their migration still runs. Each says until which one it was
# the approved body.
RETIRED_BODIES = REPO / "sql" / "security_definer_retiradas.json"
# PL/pgSQL statements no SECURITY DEFINER function may contain: dynamic loops, cursors and
# queries, procedure calls and transaction control.
DEFINER_FORBIDDEN = frozenset(
    {
        "PLpgSQL_stmt_dynfors",
        "PLpgSQL_stmt_open",
        "PLpgSQL_stmt_return_query",
        "PLpgSQL_stmt_call",
        "PLpgSQL_stmt_commit",
        "PLpgSQL_stmt_rollback",
    }
)

MIGRATION_IMPORTS = frozenset({("pathlib", "Path"), ("kbot.db.sqlfile", "execute_sql_file")})
MIGRATION_SETTINGS = frozenset({"revision", "down_revision", "branch_labels", "depends_on"})
# The only statement an upgrade() may contain: run the .sql file next to the module, which
# check_repository() analyzes. Any other path could point at SQL that is never analyzed.
SIBLING_SQL_CALL = ast.dump(
    ast.parse('execute_sql_file(Path(__file__).with_suffix(".sql"))', mode="eval").body
)


@dataclass(frozen=True)
class Violation:
    source: str
    statement: int
    message: str

    def __str__(self) -> str:
        where = f"{self.source}, statement {self.statement}" if self.statement else self.source
        return f"{where}: {self.message}"


Checker = Callable[[pg.Node], list[str]]


def check_roles_sql(text: str, source: str = "sql/roles.sql") -> list[Violation]:
    """Cluster-wide objects: roles, their settings, the database and its privileges."""
    return _check_statements(
        text,
        source,
        {
            "CreateRoleStmt": _create_role,
            "AlterRoleSetStmt": _alter_role_set,
            "GrantRoleStmt": _grant_role,
            "CreatedbStmt": _create_database,
            "GrantStmt": _grant_on_database,
        },
    )


def check_migration_sql(text: str, source: str) -> list[Violation]:
    """Objects inside the project database, created by the migrations.

    The migration that rebuilds the twelve partitioned tables (``REBUILD_MIGRATION``) may
    also lock them, set its lock timeout, check that they are empty and drop them; no other
    migration may. Every SECURITY DEFINER function is checked with its PL/pgSQL body, and
    must be revoked from PUBLIC in the same file (02 §9 and §3.9)."""
    allowed: dict[str, Checker] = {
        "CreateSchemaStmt": _create_schema,
        "CreateStmt": _create_table,
        "GrantStmt": _grant_in_database,
        "InsertStmt": _insert,
        "CommentStmt": lambda _stmt: [],
        "CreateFunctionStmt": lambda _stmt: [],  # checked with its text, below
        "CreateTrigStmt": _create_trigger,
    }
    if source in VIEWS:
        allowed["ViewStmt"] = lambda _stmt: []  # checked with its text, below
    remade = {n for n, where in grant_policy.REMADE_FUNCTIONS.items() if where == source}
    dropped = remade | {n for n, where in grant_policy.DROPPED_FUNCTIONS.items() if where == source}
    if dropped:
        allowed["DropStmt"] = lambda stmt: _drop_replaced(stmt, dropped, source)
    if source in WIDENED_CHECKS:
        allowed["AlterTableStmt"] = lambda stmt: _alter_table(stmt, source)
    if source in ONLY_ROW:
        allowed["InsertStmt"] = lambda stmt: _only_row(stmt, ONLY_ROW[source])
    if source in INDEXES:
        allowed["IndexStmt"] = lambda stmt: _create_index(stmt, INDEXES[source])
    if source == REBUILD_MIGRATION:
        allowed |= {
            "LockStmt": _lock,
            "VariableSetStmt": _set_lock_timeout,
            "AlterTableStmt": _check_empty,
            "DropStmt": _drop_partitioned,
        }
    owned = {name for name, where in grant_policy.FUNCTION_OWNED.items() if where == source}
    owned |= remade & set(grant_policy.FUNCTION_OWNED)
    if owned:
        allowed |= {
            "VariableSetStmt": _role_switch,
            "AlterOwnerStmt": lambda stmt: _give_to_function_owner(stmt, owned),
        }
    problems = _check_statements(text, source, allowed)
    try:
        statements = parse_sql(text)
    except ParseError:
        return problems  # already reported
    return (
        problems
        + _check_definer_functions(text, statements, source)
        + _check_views(text, statements, source)
        + _ownership_sequence(statements, source, owned)
    )


def check_migration_module(text: str, source: str) -> list[Violation]:
    """A migration module must have exactly the shape of migrations/script.py.mako.

    Allowed at module level: a docstring, the two imports, the four Alembic settings with
    constant values, ``upgrade()`` running only its sibling .sql file and ``downgrade()``
    raising NotImplementedError. Anything else is rejected.
    """
    try:
        tree = ast.parse(text, filename=source)
    except SyntaxError as exc:
        return [Violation(source, 0, f"Python syntax error: {exc}")]

    messages: list[str] = []
    functions: set[str] = set()
    settings: set[str] = set()
    for index, node in enumerate(tree.body):
        if index == 0 and _is_docstring(node):
            continue
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (node.module, alias.name) not in MIGRATION_IMPORTS or alias.asname:
                    messages.append(f"import not allowed: {node.module}.{alias.name}")
        elif isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if len(names) != 1 or len(node.targets) != 1 or names[0] not in MIGRATION_SETTINGS:
                messages.append("only the Alembic settings may be assigned")
            elif not _is_constant_setting(node.value):
                messages.append(f"{names[0]} must be a constant")
            else:
                settings.add(names[0])
        elif isinstance(node, ast.FunctionDef) and node.name in {"upgrade", "downgrade"}:
            functions.add(node.name)
            messages += _check_migration_function(node)
        else:
            messages.append(f"statement not allowed in a migration: {type(node).__name__}")

    if functions != {"upgrade", "downgrade"}:
        messages.append("a migration needs exactly upgrade() and downgrade()")
    if "revision" not in settings:
        messages.append("a migration needs its revision")
    return [Violation(source, 0, message) for message in messages]


def check_repository(root: Path = REPO) -> list[Violation]:
    """Check sql/roles.sql and every migration, as the CI does."""
    problems: list[Violation] = [
        Violation("tools/grant_policy.py", 0, message) for message in grant_policy.check_policy()
    ]
    roles_file = root / "sql" / "roles.sql"
    problems += check_roles_sql(_read(roles_file), _relative(roles_file, root))

    versions = root / "migrations" / "versions"
    sql_files = sorted(versions.glob("*.sql"))
    py_files = sorted(p for p in versions.glob("*.py") if p.name != "__init__.py")
    if not sql_files:
        problems.append(Violation("migrations/versions", 0, "no migration SQL files found"))
    for sql_file in sql_files:
        if not sql_file.with_suffix(".py").exists():
            problems.append(Violation(_relative(sql_file, root), 0, "SQL file without migration"))
        problems += check_migration_sql(_read(sql_file), _relative(sql_file, root))
    for py_file in py_files:
        if not py_file.with_suffix(".sql").exists():
            problems.append(Violation(_relative(py_file, root), 0, "migration without SQL file"))
        problems += check_migration_module(_read(py_file), _relative(py_file, root))
    return problems


def main() -> int:
    problems = check_repository()
    for problem in problems:
        print(f"REJECTED {problem}")
    if problems:
        print(f"sql_guard: {len(problems)} violation(s)")
        return 1
    print("sql_guard: every statement is in the whitelist")
    return 0


# --- statement checks -------------------------------------------------------------------


def _check_statements(text: str, source: str, allowed: dict[str, Checker]) -> list[Violation]:
    try:
        statements = parse_sql(text)
    except ParseError as exc:
        return [Violation(source, 0, f"SQL does not parse with the PostgreSQL 18 grammar: {exc}")]
    if not statements:
        return [Violation(source, 0, "no SQL statements")]

    problems: list[Violation] = []
    for number, raw in enumerate(statements, start=1):
        stmt = raw.stmt
        kind = type(stmt).__name__
        checker = allowed.get(kind)
        if checker is None:
            problems.append(Violation(source, number, f"statement not in the whitelist: {kind}"))
            continue
        problems += [Violation(source, number, message) for message in checker(stmt)]
    return problems


def _create_role(stmt: pg.CreateRoleStmt) -> list[str]:
    problems: list[str] = []
    if stmt.stmt_type != RoleStmtType.ROLESTMT_ROLE:
        problems.append("use CREATE ROLE, not CREATE USER or CREATE GROUP")
    if stmt.role not in PROJECT_ROLES:
        problems.append(f"unknown role: {stmt.role}")
    options = {option.defname: option for option in stmt.options or ()}
    for name in options.keys() - ROLE_OPTIONS:
        problems.append(f"role option not allowed: {name}")
    if "canlogin" not in options:
        problems.append("LOGIN or NOLOGIN must be explicit")
    password = options.get("password")
    if password is None:
        problems.append("PASSWORD NULL must be explicit")
    elif password.arg is not None:
        problems.append("roles must not have a password")
    return problems


def _alter_role_set(stmt: pg.AlterRoleSetStmt) -> list[str]:
    problems: list[str] = []
    if stmt.database is not None:
        problems.append("per-database role settings are not allowed")
    if _role_name(stmt.role) not in PROJECT_ROLES:
        problems.append(f"unknown role: {_role_name(stmt.role)}")
    if stmt.setstmt is None or stmt.setstmt.name not in ROLE_SETTINGS:
        name = stmt.setstmt.name if stmt.setstmt is not None else None
        problems.append(f"role setting not allowed: {name}")
    return problems


def _grant_role(stmt: pg.GrantRoleStmt) -> list[str]:
    problems: list[str] = []
    if not stmt.is_grant:
        return problems
    if stmt.opt:
        problems.append("role grants must not use WITH options")
    grantees = {_role_name(role) for role in stmt.grantee_roles or ()}
    for granted in stmt.granted_roles or ():
        allowed = GRANTABLE_SYSTEM_ROLES.get(granted.priv_name)
        if allowed is None:
            problems.append(f"role membership not allowed: {granted.priv_name}")
        elif not grantees <= allowed:
            problems.append(f"{granted.priv_name} may only go to {sorted(allowed)}")
    return problems


def _create_database(stmt: pg.CreatedbStmt) -> list[str]:
    problems: list[str] = []
    if stmt.dbname != DATABASE:
        problems.append(f"only the {DATABASE} database may be created")
    options = {option.defname: option.arg for option in stmt.options or ()}
    if set(options) != {"owner"} or _string_value(options["owner"]) != roles.OWNER:
        problems.append("the database must be created only with OWNER kbot_owner")
    return problems


def _grant_on_database(stmt: pg.GrantStmt) -> list[str]:
    if stmt.objtype != ObjectType.OBJECT_DATABASE:
        return ["only database privileges are granted in roles.sql"]
    problems = _grant_common(stmt, DATABASE_PRIVILEGES)
    names = {_string_value(obj) for obj in stmt.objects or ()}
    if names != {DATABASE}:
        problems.append(f"privileges only on the {DATABASE} database")
    return problems


def _create_schema(stmt: pg.CreateSchemaStmt) -> list[str]:
    problems: list[str] = []
    if stmt.schemaname not in PROJECT_SCHEMAS:
        problems.append(f"schema not in the project list: {stmt.schemaname}")
    if stmt.authrole is not None:
        problems.append("schemas belong to the migration role; AUTHORIZATION is not allowed")
    if stmt.schemaElts:
        problems.append("create schema elements in separate statements")
    return problems


def _create_table(stmt: pg.CreateStmt) -> list[str]:
    relation = stmt.relation
    if relation.schemaname not in PROJECT_SCHEMAS:
        return [f"table names must use an explicit project schema: {relation.relname}"]
    if relation.relpersistence != "p":
        return ["temporary and unlogged tables are not allowed"]
    problems = [
        f"CREATE TABLE option not allowed: {option}"
        for option in TABLE_OPTIONS
        if getattr(stmt, option, None)
    ]
    if stmt.partspec is not None:
        problems += _partition_spec(stmt)
    for element in stmt.tableElts or ():
        if isinstance(element, pg.ColumnDef):
            problems += _column(element, (relation.schemaname, relation.relname))
        elif isinstance(element, pg.Constraint):
            problems += _constraint(element)
            if element.deferrable and not (
                element.contype == ConstrType.CONSTR_FOREIGN
                and element.initdeferred
                and (element.pktable.schemaname, element.pktable.relname)
                in DEFERRED_KEYS.get((relation.schemaname, relation.relname), frozenset())
            ):
                problems.append(f"{element.contype.name}: deferred only in DEFERRED_KEYS")
        else:
            problems.append(f"table element not allowed: {type(element).__name__}")
    return problems


def _partition_spec(stmt: pg.CreateStmt) -> list[str]:
    """PARTITION BY RANGE of one timestamptz column, only on the tables of 02 §3.9."""
    relation, spec = stmt.relation, stmt.partspec
    if relation.schemaname != "market" or relation.relname not in PARTITIONED_TABLES:
        return [
            "only the twelve market tables of 02 §3.9 and the four of the feed (02 §7.3.7)"
            f" are partitioned: {relation.relname}"
        ]
    params = spec.partParams or ()
    if (
        spec.strategy != PartitionStrategy.PARTITION_STRATEGY_RANGE
        or len(params) != 1
        or not params[0].name
    ):
        return ["partition only BY RANGE of one plain column"]
    columns = {
        element.colname: [_string_value(name) for name in element.typeName.names or ()]
        for element in stmt.tableElts or ()
        if isinstance(element, pg.ColumnDef)
    }
    if columns.get(params[0].name, [])[-1:] != ["timestamptz"]:
        return [f"the partition key must be a timestamptz column: {params[0].name}"]
    return []


def _column(column: pg.ColumnDef, table: tuple[str, str] = ("", "")) -> list[str]:
    problems = [
        f"column {column.colname}: option not allowed: {option}"
        for option in COLUMN_OPTIONS
        if getattr(column, option, None)
    ]
    problems += [f"column {column.colname}: {problem}" for problem in _type(column.typeName)]
    constraints = list(column.constraints or ())
    deferrable = any(
        c.contype == ConstrType.CONSTR_FOREIGN
        and (c.pktable.schemaname, c.pktable.relname) == DEFERRED_REFERENCE
        for c in constraints
    )
    for constraint in constraints:
        if deferrable and constraint.contype in (
            ConstrType.CONSTR_ATTR_DEFERRABLE,
            ConstrType.CONSTR_ATTR_DEFERRED,
        ):
            continue  # the reference of a row of the feed to its batch (DEFERRED_REFERENCE)
        if (
            constraint.contype == ConstrType.CONSTR_GENERATED
            and (*table, column.colname) not in GENERATED_COLUMNS
        ):
            problems.append(f"column {column.colname}: GENERATED only in {GENERATED_COLUMNS}")
            continue
        problems += [f"column {column.colname}: {problem}" for problem in _constraint(constraint)]
    return problems


def _create_index(stmt: pg.IndexStmt, indexes: Indexes) -> list[str]:
    """One of the ``indexes`` of its migration, exactly: its table, name, columns (each a plain
    one, or the expression written there), uniqueness and WHERE (one boolean column, or the
    condition written there); a B-tree with no other option."""
    relation = stmt.relation
    expected = indexes.get((relation.relname, stmt.idxname or ""))
    if relation.schemaname != "market" or expected is None:
        return [f"index not allowed: {relation.relname}.{stmt.idxname}"]
    columns, unique, where = expected
    names = tuple(
        element.name or RawStream()(element.expr)
        for element in stmt.indexParams or ()
        if isinstance(element, pg.IndexElem)
        and not (element.collation or element.opclass or element.opclassopts)
        and element.ordering == 0
        and element.nulls_ordering == 0
    )
    problems = []
    if names != columns or len(stmt.indexParams or ()) != len(columns):
        problems.append(f"index {stmt.idxname}: columns {names} instead of {columns}")
    if bool(stmt.unique) != unique:
        problems.append(f"index {stmt.idxname}: unique must be {unique}")
    clause = stmt.whereClause
    if isinstance(clause, pg.ColumnRef) and len(clause.fields) == 1:
        got = _string_value(clause.fields[0])
    else:
        got = None if clause is None else RawStream()(clause)
    if (clause is not None or where is not None) and got != where:
        problems.append(f"index {stmt.idxname}: WHERE must be {where}")
    for option in (
        "indexIncludingParams",
        "options",
        "tableSpace",
        "excludeOpNames",
        "concurrent",
        "if_not_exists",
        "nulls_not_distinct",
    ):
        if getattr(stmt, option, None):
            problems.append(f"index {stmt.idxname}: option not allowed: {option}")
    if stmt.accessMethod not in (None, "btree"):
        problems.append(f"index {stmt.idxname}: only B-tree")
    return problems


def _type(type_name: pg.TypeName) -> list[str]:
    names = [_string_value(name) for name in type_name.names or ()]
    if not names or (len(names) == 2 and names[0] != "pg_catalog") or len(names) > 2:
        return [f"type not allowed: {'.'.join(map(str, names))}"]
    problems = []
    if names[-1] not in COLUMN_TYPES:
        problems.append(f"type not allowed: {names[-1]}")
    if type_name.setof or type_name.pct_type or type_name.arrayBounds:
        problems.append("SETOF, %TYPE and array types are not allowed")
    for modifier in type_name.typmods or ():
        if not (isinstance(modifier, pg.A_Const) and isinstance(modifier.val, pg.Integer)):
            problems.append("type modifiers must be integer constants")
    return problems


def _constraint(constraint: pg.Constraint) -> list[str]:
    kind = constraint.contype
    if kind in (ConstrType.CONSTR_NOTNULL, ConstrType.CONSTR_NULL):
        return []
    if kind == ConstrType.CONSTR_DEFAULT:
        return _expression(constraint.raw_expr, "DEFAULT", DEFAULT_FUNCTIONS)
    if kind == ConstrType.CONSTR_CHECK:
        return _expression(
            constraint.raw_expr, "CHECK", frozenset(), CHECK_CALLS, column_calls=COLUMN_CALLS
        )
    if kind == ConstrType.CONSTR_IDENTITY:
        # E4c-4b: an id that orders an insert-only table, GENERATED BY DEFAULT AS IDENTITY
        # with no sequence options, so that its functions can take the next value themselves.
        if constraint.generated_when != "d" or constraint.options:
            return ["IDENTITY only as GENERATED BY DEFAULT AS IDENTITY, without options"]
        return []
    if kind == ConstrType.CONSTR_GENERATED:
        # F5-C2: a column the base computes from its row, stored, with the calls of a CHECK
        # (feed_trades.adelantada, F5E3C2-14): no writer can give it another value.
        if constraint.generated_when != "a" or getattr(constraint, "generated_kind", "s") != "s":
            return ["GENERATED only as GENERATED ALWAYS AS (...) STORED"]
        return _expression(
            constraint.raw_expr,
            "GENERATED",
            frozenset(),
            GENERATED_CALLS,
            column_calls=COLUMN_CALLS,
        )
    if kind in (ConstrType.CONSTR_PRIMARY, ConstrType.CONSTR_UNIQUE):
        return [
            f"{kind.name}: option not allowed: {option}"
            for option in INDEX_OPTIONS
            if getattr(constraint, option, None)
        ]
    if kind == ConstrType.CONSTR_FOREIGN:
        problems = []
        if getattr(constraint.pktable, "schemaname", None) not in PROJECT_SCHEMAS:
            problems.append("foreign keys must reference a table of a project schema")
        if {constraint.fk_upd_action, constraint.fk_del_action} - FOREIGN_KEY_ACTIONS:
            problems.append("foreign keys may only use NO ACTION or RESTRICT")
        if constraint.fk_del_set_cols:
            problems.append("foreign keys may not set columns on delete")
        return problems
    return [f"constraint not allowed: {kind.name}"]


def _expression(
    node: object,
    context: str,
    functions: frozenset[str],
    calls: Mapping[tuple[str, ...], frozenset[str]] | None = None,
    column_calls: frozenset[str] = frozenset(),
) -> list[str]:
    """Check a CHECK or DEFAULT expression against a whitelist of node kinds. ``functions``
    may be called without arguments; ``calls`` with two, the first a constant of its set;
    ``column_calls`` with one plain column."""
    problems: list[str] = []
    calls = calls or {}

    def visit(item: object) -> None:
        if item is None or isinstance(item, pg.A_Const):
            return
        if isinstance(item, tuple):
            for element in item:
                visit(element)
        elif isinstance(item, pg.ColumnRef):
            fields = item.fields or ()
            if len(fields) != 1 or not isinstance(fields[0], pg.String):
                problems.append(f"{context}: only plain column names may be referenced")
        elif isinstance(item, pg.A_Expr):
            operator = [_string_value(name) for name in item.name or ()]
            if item.kind not in EXPRESSION_KINDS or len(operator) != 1:
                problems.append(f"{context}: expression kind not allowed: {item.kind.name}")
            elif operator[0] not in EXPRESSION_OPERATORS:
                problems.append(f"{context}: operator not allowed: {operator[0]}")
            visit(item.lexpr)
            visit(item.rexpr)
        elif isinstance(item, pg.BoolExpr):
            visit(item.args)
        elif isinstance(item, pg.NullTest | pg.BooleanTest):
            visit(item.arg)
        elif isinstance(item, pg.TypeCast):
            problems.extend(f"{context}: {problem}" for problem in _type(item.typeName))
            visit(item.arg)
        elif isinstance(item, pg.FuncCall):
            parts = tuple(str(_string_value(part)) for part in item.funcname or ())
            name = ".".join(parts)
            modifiers = (
                item.agg_order
                or item.agg_filter
                or item.over
                or item.agg_star
                or item.agg_distinct
                or item.func_variadic
            )
            constants = calls.get(parts)
            if (
                name in column_calls
                and not modifiers
                and len(item.args or ()) == 1
                and isinstance(item.args[0], pg.ColumnRef)
            ):
                visit(item.args[0])
            elif constants is not None and not modifiers and len(item.args or ()) == 2:
                first = item.args[0]
                if (
                    isinstance(first, pg.A_Const)
                    and isinstance(first.val, pg.String)
                    and first.val.sval in constants
                ):
                    visit(item.args[1:])
                else:
                    problems.append(f"{context}: {name}() needs a first argument in {constants}")
            elif name not in functions or item.args or modifiers:
                problems.append(f"{context} may not call {name}()")
        else:
            problems.append(f"{context}: expression not allowed: {type(item).__name__}")

    visit(node)
    return problems


def _grant_in_database(stmt: pg.GrantStmt) -> list[str]:
    if stmt.objtype == ObjectType.OBJECT_SCHEMA:
        problems = _grant_common(stmt, SCHEMA_PRIVILEGES)
        targets = [(grant_policy.SCHEMA, _string_value(obj)) for obj in stmt.objects or ()]
        if stmt.is_grant:
            for _kind, schema in targets:
                if schema not in PROJECT_SCHEMAS:
                    problems.append(f"grants only on project schemas: {schema}")
    elif stmt.objtype == ObjectType.OBJECT_TABLE:
        problems = _grant_common(stmt, TABLE_PRIVILEGES, grant_policy.COLUMN_PRIVILEGES)
        targets = []
        for obj in stmt.objects or ():
            schema = getattr(obj, "schemaname", None)
            if schema not in PROJECT_SCHEMAS:
                problems.append("table grants need an explicit project schema")
            targets.append((grant_policy.TABLE, f"{schema}.{getattr(obj, 'relname', None)}"))
    elif stmt.objtype == ObjectType.OBJECT_FUNCTION:
        problems = _grant_common(stmt, grant_policy.FUNCTION_PRIVILEGES)
        targets = []
        for obj in stmt.objects or ():
            signature = _function_signature(obj.objname, obj.objargs)
            if signature not in DEFINER_FUNCTIONS:
                problems.append(f"privileges only on the functions of 02 §3.9: {signature}")
            targets.append((grant_policy.FUNCTION, signature))
    else:
        return [f"grants on {stmt.objtype.name} are not allowed"]

    if stmt.is_grant and not problems:
        problems += _grants_outside_the_matrix(stmt, targets)
    return problems


def _grants_outside_the_matrix(stmt: pg.GrantStmt, targets: list[tuple[str, str]]) -> list[str]:
    """Every (role, privilege, object) must be in the exact matrix of tools/grant_policy.py."""
    problems: list[str] = []
    for privilege in stmt.privileges or ():
        for kind, target in targets:
            # A column-level privilege is one grant per column (F5-E1b, 02 §5.8.6).
            objects = (
                [
                    (grant_policy.COLUMN, f"{target}.{_string_value(column)}")
                    for column in privilege.cols or ()
                ]
                if privilege.cols
                else [(kind, target)]
            )
            for grantee in stmt.grantees or ():
                for object_kind, name in objects:
                    grant = Grant(str(_role_name(grantee)), privilege.priv_name, object_kind, name)
                    if grant in ALLOWED_GRANTS or grant in DROPPED_GRANTS:
                        continue
                    reason = section_9_conflict(grant) or "not in the role matrix (grant_policy.py)"
                    problems.append(f"grant not allowed: {grant}: {reason}")
    return problems


def _grant_common(
    stmt: pg.GrantStmt,
    allowed_privileges: frozenset[str],
    column_privileges: frozenset[str] = frozenset(),
) -> list[str]:
    problems: list[str] = []
    if stmt.targtype != GrantTargetType.ACL_TARGET_OBJECT:
        problems.append("grants must name each object (no ALL ... IN SCHEMA)")
    if not stmt.is_grant:
        return problems
    if stmt.grant_option:
        problems.append("WITH GRANT OPTION is not allowed")
    if stmt.privileges is None:
        problems.append("GRANT ALL is not allowed; name each privilege")
    else:
        for privilege in stmt.privileges:
            if privilege.cols:
                if privilege.priv_name not in column_privileges:
                    problems.append("column-level grants are not allowed")
            elif privilege.priv_name not in allowed_privileges:
                problems.append(f"privilege not allowed: {privilege.priv_name}")
    for grantee in stmt.grantees or ():
        if grantee.roletype == RoleSpecType.ROLESPEC_PUBLIC:
            problems.append("nothing is granted to PUBLIC")
        elif _role_name(grantee) == roles.OWNER and stmt.objtype == ObjectType.OBJECT_FUNCTION:
            continue  # its procedure (02 §7.5.11): the matrix and _ownership_sequence say which
        elif _role_name(grantee) not in LOGIN_ROLES and _role_name(grantee) != roles.FUNCTION_OWNER:
            problems.append(f"grantee not allowed: {_role_name(grantee)}")
    return problems


def _insert(stmt: pg.InsertStmt) -> list[str]:
    relation = stmt.relation
    target = (relation.schemaname, relation.relname)
    if target not in INSERT_TARGETS:
        return [f"INSERT not allowed into {relation.schemaname}.{relation.relname}"]
    problems: list[str] = []
    select = stmt.selectStmt
    if stmt.returningClause or stmt.onConflictClause or stmt.withClause:
        problems.append("INSERT may not use RETURNING, ON CONFLICT or WITH")
    if not isinstance(select, pg.SelectStmt) or not select.valuesLists:
        return [*problems, "INSERT must use VALUES"]
    for row in select.valuesLists:
        for value in row:
            if not isinstance(value, pg.A_Const) or value.isnull:
                problems.append("INSERT values must be non-null constants")
    return problems


def _only_row(stmt: pg.InsertStmt, expected: str) -> list[str]:
    written = RawStream()(stmt)
    return [] if written == expected else [f"INSERT must be exactly: {expected}; not {written}"]


# --- the rebuild migration (REBUILD_MIGRATION only) --------------------------------------


def _partitioned(relation: pg.RangeVar) -> bool:
    return relation.schemaname == "market" and relation.relname in PARTITIONED_TABLES


def _lock(stmt: pg.LockStmt) -> list[str]:
    problems = [] if stmt.mode == ACCESS_EXCLUSIVE else ["LOCK only IN ACCESS EXCLUSIVE MODE"]
    problems += [
        f"LOCK only the twelve partitioned tables: {relation.relname}"
        for relation in stmt.relations or ()
        if not _partitioned(relation)
    ]
    return problems


def _set_lock_timeout(stmt: pg.VariableSetStmt) -> list[str]:
    if stmt.kind != VariableSetKind.VAR_SET_VALUE or not stmt.is_local:
        return ["only SET LOCAL lock_timeout is allowed"]
    return [] if stmt.name == "lock_timeout" else ["only SET LOCAL lock_timeout is allowed"]


def _check_empty(stmt: pg.AlterTableStmt) -> list[str]:
    """ALTER TABLE only to add a validated CHECK (false): it fails if the table has a row."""
    if not _partitioned(stmt.relation) or stmt.objtype != ObjectType.OBJECT_TABLE:
        return [f"ALTER TABLE only on the twelve partitioned tables: {stmt.relation.relname}"]
    commands = stmt.cmds or ()
    command = commands[0] if len(commands) == 1 else None
    constraint = getattr(command, "def_", None)
    if (
        command is None
        or command.subtype != AlterTableType.AT_AddConstraint
        or not isinstance(constraint, pg.Constraint)
        or constraint.contype != ConstrType.CONSTR_CHECK
        or constraint.skip_validation
        or not _is_false(constraint.raw_expr)
    ):
        return ["ALTER TABLE may only add a validated CHECK (false), to prove the table empty"]
    return []


def _alter_table(stmt: pg.AlterTableStmt, source: str) -> list[str]:
    """ALTER TABLE only to drop one of the WIDENED_CHECKS of its migration, or to add it again as
    a CHECK that passes the rules of every CHECK: a closed list replaced by a wider one (02
    §7.2.9); or to add one of its ADDED_COLUMNS, and its CHECK (02 §7.10.8); or
    one of its TURN_COLUMNS (02 §7.8.6)."""
    first = (stmt.cmds or (None,))[0]
    if source in TURN_COLUMNS and getattr(first, "subtype", None) == AlterTableType.AT_AddColumn:
        return _add_turn(stmt, TURN_COLUMNS[source])
    widened, added = WIDENED_CHECKS[source], ADDED_COLUMNS.get(source, {})
    commands = stmt.cmds or ()
    command = commands[0] if len(commands) == 1 else None
    relation = (stmt.relation.schemaname, stmt.relation.relname)
    if command is None or stmt.objtype != ObjectType.OBJECT_TABLE:
        return ["ALTER TABLE: one command on a table"]
    constraint = getattr(command, "def_", None)
    if command.subtype == AlterTableType.AT_DropConstraint:
        name = command.name
        problems = [] if not command.missing_ok else ["DROP CONSTRAINT without IF EXISTS"]
    elif command.subtype == AlterTableType.AT_AddConstraint and isinstance(
        constraint, pg.Constraint
    ):
        name = constraint.conname
        problems = [] if constraint.contype == ConstrType.CONSTR_CHECK else ["only a CHECK"]
        if constraint.skip_validation:
            problems.append("the CHECK must be validated")
        problems += _constraint(constraint)
        if relation in added and name == added[relation][1]:
            return problems
    elif command.subtype == AlterTableType.AT_AddColumn and isinstance(constraint, pg.ColumnDef):
        if relation not in added or constraint.colname != added[relation][0]:
            return [f"not an added column: {'.'.join((*relation, str(constraint.colname)))}"]
        problems = ["ADD COLUMN without IF NOT EXISTS"] if command.missing_ok else []
        if constraint.constraints or constraint.raw_default:
            problems.append("an added column is empty in the rows that are: only its name and type")
        return problems + _column(constraint)
    else:
        return ["ALTER TABLE may only drop and add one of the widened CHECKs, or add a column"]
    if (*relation, name) not in widened:
        problems.append(f"not a widened CHECK: {'.'.join(str(x) for x in (*relation, name))}")
    return problems


def _add_turn(stmt: pg.AlterTableStmt, added: frozenset[tuple[str, str, str]]) -> list[str]:
    """ALTER TABLE only to add one of TURN_COLUMNS, with the rules of every column."""
    commands = stmt.cmds or ()
    command = commands[0] if len(commands) == 1 else None
    column = getattr(command, "def_", None)
    if (
        command is None
        or stmt.objtype != ObjectType.OBJECT_TABLE
        or command.subtype != AlterTableType.AT_AddColumn
        or command.missing_ok
        or not isinstance(column, pg.ColumnDef)
    ):
        return ["ALTER TABLE may only add one column to a table"]
    table = (stmt.relation.schemaname, stmt.relation.relname)
    problems = _column(column, table)
    if (*table, column.colname) not in added:
        problems.append(f"not a column to add: {'.'.join(map(str, (*table, column.colname)))}")
    if [_string_value(name) for name in column.typeName.names or ()][-1:] != ["int8"]:
        problems.append("a turn is int8")
    return problems


def _is_false(node: object) -> bool:
    if isinstance(node, pg.TypeCast):  # older grammars: 'f'::bool
        node = node.arg
        return isinstance(node, pg.A_Const) and _string_value(node.val) in {"f", "false"}
    return (
        isinstance(node, pg.A_Const)
        and isinstance(node.val, pg.Boolean)
        and node.val.boolval is False
    )


def _drop_partitioned(stmt: pg.DropStmt) -> list[str]:
    if stmt.removeType != ObjectType.OBJECT_TABLE:
        return ["DROP only tables"]
    problems = []
    if stmt.behavior != DropBehavior.DROP_RESTRICT:
        problems.append("DROP ... CASCADE is not allowed")
    if stmt.missing_ok:
        problems.append("DROP ... IF EXISTS is not allowed")
    for obj in stmt.objects or ():
        names = [_string_value(name) for name in obj]
        if len(names) != 2 or names[0] != "market" or names[1] not in PARTITIONED_TABLES:
            problems.append(f"DROP only the twelve partitioned tables: {'.'.join(map(str, names))}")
    return problems


def _drop_replaced(stmt: pg.DropStmt, dropped: set[str], source: str) -> list[str]:
    """DROP FUNCTION only of a function this migration replaces (grant_policy), and DROP TRIGGER
    only of those of DROPPED_TRIGGERS, that ran one of them."""
    if stmt.removeType == ObjectType.OBJECT_TRIGGER:
        names = [tuple(_string_value(part) for part in obj) for obj in stmt.objects or ()]
        ours = {key for key, where in DROPPED_TRIGGERS.items() if where == source}
        problems = [f"DROP TRIGGER not allowed here: {name}" for name in names if name not in ours]
        if stmt.behavior != DropBehavior.DROP_RESTRICT or stmt.missing_ok:
            problems.append("DROP TRIGGER without CASCADE and without IF EXISTS")
        return problems
    if stmt.removeType != ObjectType.OBJECT_FUNCTION:
        return ["DROP only the functions this migration replaces"]
    problems = []
    if stmt.behavior != DropBehavior.DROP_RESTRICT:
        problems.append("DROP ... CASCADE is not allowed")
    if stmt.missing_ok:
        problems.append("DROP ... IF EXISTS is not allowed")
    for obj in stmt.objects or ():
        signature = _function_signature(obj.objname, obj.objargs)
        if signature not in dropped:
            problems.append(f"DROP FUNCTION not allowed here: {signature}")
    return problems


def _create_trigger(stmt: pg.CreateTrigStmt) -> list[str]:
    """Only the triggers of TRIGGERS, each with its function, its moment, its events and its
    level; only the deferred check of the group is a CONSTRAINT TRIGGER, and it is DEFERRABLE
    INITIALLY DEFERRED. No condition, columns, transition tables or arguments."""
    key = (stmt.relation.schemaname, stmt.relation.relname, stmt.trigname)
    function = _function_signature(stmt.funcname, ())
    spec = TRIGGERS.get(key)
    if spec is None or spec.function != function:
        return [f"trigger not allowed: {key} -> {function}"]
    problems = []
    if stmt.timing != spec.timing or stmt.events != spec.events or bool(stmt.row) != spec.row:
        problems.append(f"{key[2]}: a trigger has exactly the moment, events and level of {spec}")
    if bool(stmt.isconstraint) != spec.deferred or (
        spec.deferred and not (stmt.deferrable and stmt.initdeferred)
    ):
        problems.append(f"{key[2]}: only the check of the group is deferred, and always is")
    if stmt.replace or stmt.whenClause or stmt.columns or stmt.args or stmt.constrrel:
        problems.append("a trigger has no OR REPLACE, WHEN, columns, FROM or arguments")
    if stmt.transitionRels:
        problems.append("a trigger has no transition tables")
    return problems


# --- the owner of the functions of kbot_fn_owner (F5-E1b, 02 §5.8.6) ----------------------


def _is_role_switch(stmt: object, *, reset: bool) -> bool:
    if not isinstance(stmt, pg.VariableSetStmt) or stmt.name != "role" or stmt.is_local:
        return False
    if reset:
        return stmt.kind == VariableSetKind.VAR_RESET
    values = [_string_value(getattr(arg, "val", None)) for arg in stmt.args or ()]
    return stmt.kind == VariableSetKind.VAR_SET_VALUE and values == [roles.OWNER]


def _role_switch(stmt: pg.VariableSetStmt) -> list[str]:
    if _is_role_switch(stmt, reset=True) or _is_role_switch(stmt, reset=False):
        return []
    return ["only RESET ROLE and SET ROLE kbot_owner, around ALTER FUNCTION ... OWNER TO"]


def _grants_to_owner(stmt: object) -> bool:
    return (
        isinstance(stmt, pg.GrantStmt)
        and bool(stmt.is_grant)
        and any(_role_name(grantee) == roles.OWNER for grantee in stmt.grantees or ())
    )


def _is_owner_execute(stmt: object, signature: str) -> bool:
    """GRANT EXECUTE ON FUNCTION <signature> TO kbot_owner, of one function and one role."""
    return (
        _grants_to_owner(stmt)
        and isinstance(stmt, pg.GrantStmt)
        and stmt.objtype == ObjectType.OBJECT_FUNCTION
        and len(stmt.grantees) == 1
        and [_function_signature(o.objname, o.objargs) for o in stmt.objects or ()] == [signature]
    )


def _give_to_function_owner(stmt: pg.AlterOwnerStmt, owned: set[str]) -> list[str]:
    target = stmt.object
    if stmt.objectType != ObjectType.OBJECT_FUNCTION or not isinstance(target, pg.ObjectWithArgs):
        return ["ALTER ... OWNER only of a function"]
    signature = _function_signature(target.objname, target.objargs)
    problems = []
    if signature not in owned:
        problems.append(f"{signature} is not given to kbot_fn_owner by this migration")
    if _role_name(stmt.newowner) != roles.FUNCTION_OWNER:
        problems.append(f"{signature}: its owner can only be kbot_fn_owner")
    return problems


def _of_function_owner(stmt: object, source: str) -> bool:
    """The other two statements that kbot_owner cannot run, over a function of kbot_fn_owner that
    already is: its DROP and its new body (grant_policy.REPLACED_FUNCTIONS)."""
    if isinstance(stmt, pg.DropStmt) and stmt.removeType == ObjectType.OBJECT_FUNCTION:
        return any(
            _function_signature(o.objname, o.objargs) in grant_policy.FUNCTION_OWNED
            for o in stmt.objects or ()
        )
    return (
        isinstance(stmt, pg.CreateFunctionStmt)
        and bool(stmt.replace)
        and _replaced_here(_function_signature(stmt.funcname, stmt.parameters), source)
    )


def _replaced_here(signature: str, source: str) -> bool:
    return grant_policy.REPLACED_FUNCTIONS.get(signature) == source


def _ownership_sequence(statements: Any, source: str, owned: set[str]) -> list[Violation]:
    """Each function of FUNCTION_OWNED of this migration is created, revoked from PUBLIC and
    then given to kbot_fn_owner exactly once, between RESET ROLE and SET ROLE kbot_owner; the
    role changes nothing else. Elsewhere the whitelist already rejects both statements.
    An EXECUTE for kbot_owner goes right after the ALTER of its function (F5E5A-01): before,
    the change of owner would give it to the new owner, and kbot_owner would be without it."""
    if not owned:
        return []
    items = [raw.stmt for raw in statements]
    problems: list[Violation] = []
    given: dict[str, int] = {}
    revoked: dict[str, int] = {}
    owner_grants: set[int] = set()  # the statements that give kbot_owner its EXECUTE
    for number, stmt in enumerate(items, start=1):
        if (
            isinstance(stmt, pg.GrantStmt)
            and not stmt.is_grant
            and stmt.objtype == ObjectType.OBJECT_FUNCTION
            and any(g.roletype == RoleSpecType.ROLESPEC_PUBLIC for g in stmt.grantees or ())
        ):
            for obj in stmt.objects or ():
                revoked.setdefault(_function_signature(obj.objname, obj.objargs), number)
        if isinstance(stmt, pg.AlterOwnerStmt) and isinstance(stmt.object, pg.ObjectWithArgs):
            signature = _function_signature(stmt.object.objname, stmt.object.objargs)
            if signature in given:
                problems.append(Violation(source, number, f"{signature} is given twice"))
            given[signature] = number
            before = items[number - 2] if number >= 2 else None
            after = items[number] if number < len(items) else None
            if after is not None and _is_owner_execute(after, signature):
                owner_grants.add(number + 1)
                after = items[number + 1] if number + 1 < len(items) else None
            if not (_is_role_switch(before, reset=True) and _is_role_switch(after, reset=False)):
                problems.append(
                    Violation(
                        source, number, "ALTER ... OWNER goes between RESET ROLE and SET ROLE"
                    )
                )
            if revoked.get(signature, number) >= number:
                problems.append(
                    Violation(source, number, f"{signature}: REVOKE FROM PUBLIC goes first")
                )
        elif isinstance(stmt, pg.VariableSetStmt):
            neighbours = items[max(0, number - 2) : number + 1]
            if number - 1 in owner_grants:
                continue
            if not any(
                isinstance(item, pg.AlterOwnerStmt) or _of_function_owner(item, source)
                for item in neighbours
            ):
                problems.append(
                    Violation(source, number, "a change of role only around ALTER ... OWNER")
                )
        elif _of_function_owner(stmt, source):
            before = items[number - 2] if number >= 2 else None
            after = items[number] if number < len(items) else None
            if not (_is_role_switch(before, reset=True) and _is_role_switch(after, reset=False)):
                problems.append(
                    Violation(
                        source, number, "what is of kbot_fn_owner, between RESET ROLE and SET ROLE"
                    )
                )
        elif _grants_to_owner(stmt) and number not in owner_grants:
            problems.append(
                Violation(source, number, "EXECUTE to kbot_owner goes right after its ALTER")
            )
    for signature in sorted(owned - set(given)):
        problems.append(Violation(source, 0, f"{signature} is not given to kbot_fn_owner"))
    return problems


def _statement_text(text: str, raw: Any) -> str:
    """The text of a statement. pglast gives its place in characters of the text, not in bytes."""
    start = raw.stmt_location or 0
    return text[start : start + raw.stmt_len if raw.stmt_len else len(text)]


def _check_views(text: str, statements: Any, source: str) -> list[Violation]:
    """Each view of ``VIEWS`` is created once, and it is the approved one to the letter."""
    problems: list[Violation] = []
    approved = dict(VIEWS.get(source, {}))
    for number, raw in enumerate(statements, start=1):
        if not isinstance(raw.stmt, pg.ViewStmt):
            continue
        name = f"{raw.stmt.view.schemaname}.{raw.stmt.view.relname}"
        digest = hashlib.sha256(_statement_text(text, raw).strip().encode("utf-8")).hexdigest()
        if approved.pop(name, None) != digest:
            problems.append(Violation(source, number, f"the view {name} is not the approved one"))
    problems += [Violation(source, 0, f"the view {name} is not created") for name in approved]
    return problems


# --- SECURITY DEFINER functions (02 §9 and §3.9) ------------------------------------------


def _check_definer_functions(text: str, statements: Any, source: str) -> list[Violation]:
    """Each function created is one of the three of 02 §3.9, hardened, with only approved
    dynamic statements, and revoked from PUBLIC in the same migration."""
    problems: list[Violation] = []
    created: dict[str, int] = {}
    revoked: set[str] = set()
    for number, raw in enumerate(statements, start=1):
        stmt = raw.stmt
        if isinstance(stmt, pg.CreateFunctionStmt):
            signature = _function_signature(stmt.funcname, stmt.parameters)
            created.setdefault(signature, number)
            statement = _statement_text(text, raw)
            problems += [
                Violation(source, number, message)
                for message in _create_function(stmt, signature, statement, source)
            ]
        elif (
            isinstance(stmt, pg.GrantStmt)
            and not stmt.is_grant
            and not stmt.grant_option  # REVOKE GRANT OPTION FOR keeps EXECUTE
            and stmt.objtype == ObjectType.OBJECT_FUNCTION
            and stmt.privileges is None
            and any(g.roletype == RoleSpecType.ROLESPEC_PUBLIC for g in stmt.grantees or ())
        ):
            revoked |= {_function_signature(o.objname, o.objargs) for o in stmt.objects or ()}
    for signature, number in created.items():
        if signature not in revoked and not _replaced_here(signature, source):
            problems.append(
                Violation(source, number, f"{signature}: REVOKE ALL FROM PUBLIC missing")
            )
    return problems


def _create_function(
    stmt: pg.CreateFunctionStmt, signature: str, statement: str, migration: str
) -> list[str]:
    if signature not in DEFINER_FUNCTIONS:
        return [f"function not allowed: {signature} (only those of 02 §3.9)"]
    problems = []
    if bool(stmt.replace) != _replaced_here(signature, migration) or stmt.is_procedure:
        problems.append(f"{signature}: CREATE OR REPLACE and procedures are not allowed")
    language = security = None
    settings: dict[str, tuple[str, ...]] = {}
    for option in stmt.options or ():
        if option.defname == "language":
            language = _string_value(option.arg)
        elif option.defname == "security":
            security = getattr(option.arg, "boolval", None)
        elif (
            option.defname == "set"
            and isinstance(option.arg, pg.VariableSetStmt)
            and option.arg.kind == VariableSetKind.VAR_SET_VALUE
        ):
            settings[option.arg.name.lower()] = tuple(
                str(_string_value(arg.val)) for arg in option.arg.args or ()
            )
        elif option.defname != "as":
            problems.append(f"{signature}: function option not allowed: {option.defname}")
    if language != "plpgsql":
        problems.append(f"{signature}: LANGUAGE plpgsql only")
    if security is not True:
        problems.append(f"{signature}: must be SECURITY DEFINER")
    expected = DEFINER_SETTINGS.get(signature.split(".", 1)[0])
    if settings != expected:
        problems.append(f"{signature}: its SET must be exactly {expected}")
    body = next((option.arg for option in stmt.options or () if option.defname == "as"), None)
    source = _string_value(body[0]) if isinstance(body, tuple) and body else None
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest() if source is not None else None
    if digest is None or digest != _approved_body(signature, migration):
        problems.append(f"{signature}: its body is not the approved one ({APPROVED_BODIES.name})")
    return problems + [f"{signature}: {message}" for message in _definer_body(statement, signature)]


def _approved_body(signature: str, migration: str) -> str | None:
    """The one that the function had to have in that migration: the live one, or the one that a
    later migration dropped, made again or wrote with another body."""
    live, retired = _approved_bodies()
    if signature in grant_policy.REPLACED_FUNCTIONS and signature not in retired:
        return None
    until = [(where, body) for where, body in retired.get(signature, ()) if migration < where]
    return min(until)[1] if until else live.get(signature)


@functools.cache
def _approved_bodies() -> tuple[dict[str, str], dict[str, list[tuple[str, str]]]]:
    entries = json.loads(APPROVED_BODIES.read_text(encoding="utf-8"))
    retired: dict[str, list[tuple[str, str]]] = {}
    for entry in json.loads(RETIRED_BODIES.read_text(encoding="utf-8")):
        given = (entry.get("retirada_por") or entry["sustituida_por"], entry["body_sha256"])
        retired.setdefault(entry["signature"], []).append(given)
    return {entry["signature"]: entry["body_sha256"] for entry in entries}, retired


def _definer_body(statement: str, signature: str = "") -> list[str]:
    try:
        tree = json.loads(parse_plpgsql_json(statement))
    except (ParseError, ValueError) as exc:
        return [f"its PL/pgSQL body does not parse: {exc}"]
    problems: list[str] = []
    for kind, node in _plpgsql_statements(tree):
        if kind in DEFINER_FORBIDDEN:
            problems.append(f"{kind} is not allowed")
        elif kind == "PLpgSQL_stmt_dynexecute":
            problems += _dynamic_statement(node.get("query"))
        elif kind == "PLpgSQL_stmt_execsql":
            problems += _static_statement(node.get("sqlstmt"))
        elif kind == "PLpgSQL_stmt_perform":
            problems += _perform(node.get("expr"), signature == ACCOUNT_LOCK_FUNCTION)
    return problems


def _perform(expr: Any, account: bool = False) -> list[str]:
    """PERFORM only takes an advisory lock of transaction, exclusive or shared:
    pg_advisory_xact_lock(<integer constant>) or pg_advisory_xact_lock_shared(<...>). In the
    function of the paper accounts (``account``), and only there, pg_advisory_xact_lock(<int4>,
    <int4>), the form no other lock of the project uses (F5E5-01)."""
    query = _expression_text(expr)
    try:
        statements = parse_sql(query) if query else ()
    except ParseError:
        statements = ()
    select = statements[0].stmt if len(statements) == 1 else None
    targets = select.targetList if isinstance(select, pg.SelectStmt) else None
    call = targets[0].val if targets and len(targets) == 1 else None
    if (
        isinstance(select, pg.SelectStmt)
        and not (select.fromClause or select.withClause or select.whereClause)
        and isinstance(call, pg.FuncCall)
        and len(call.funcname or ()) == 1
        and _string_value(call.funcname[0]) in ADVISORY_LOCKS
        and (
            (
                account
                and _string_value(call.funcname[0]) == "pg_advisory_xact_lock"
                and _two_int4(call)
            )
            or (
                len(call.args or ()) == 1
                and isinstance(call.args[0], pg.A_Const)
                and isinstance(call.args[0].val, pg.Integer)
            )
        )
    ):
        return []
    return [f"PERFORM may only take the advisory lock: {query!r}"]


def _two_int4(call: pg.FuncCall) -> bool:
    """Two arguments, each written as a cast to int4: never the form of one bigint."""
    args = call.args or ()
    return len(args) == 2 and all(
        isinstance(arg, pg.TypeCast)
        and _string_value((arg.typeName.names or ("",))[-1]) == "int4"
        and not arg.typeName.arrayBounds
        for arg in args
    )


def _plpgsql_statements(node: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key.startswith("PLpgSQL_stmt_") and isinstance(value, dict):
                yield key, value
            yield from _plpgsql_statements(value)
    elif isinstance(node, list):
        for item in node:
            yield from _plpgsql_statements(item)


def _expression_text(expr: Any) -> str | None:
    inner = expr.get("PLpgSQL_expr") if isinstance(expr, dict) else None
    query = inner.get("query") if isinstance(inner, dict) else None
    return query if isinstance(query, str) else None


def _dynamic_statement(expr: Any) -> list[str]:
    """EXECUTE format('<approved template>', ...): nothing else builds a statement."""
    query = _expression_text(expr)
    try:
        statements = parse_sql(f"SELECT {query}") if query else ()
    except ParseError:
        statements = ()
    select = statements[0].stmt if len(statements) == 1 else None
    targets = select.targetList if isinstance(select, pg.SelectStmt) else None
    call = targets[0].val if targets and len(targets) == 1 else None
    if (
        not isinstance(call, pg.FuncCall)
        or [_string_value(part) for part in call.funcname or ()] != ["format"]
        or not call.args
        or not isinstance(call.args[0], pg.A_Const)
        or not isinstance(call.args[0].val, pg.String)
    ):
        return [f"EXECUTE must build its statement with format() and a template: {query!r}"]
    template = call.args[0].val.sval
    return [] if template in DYNAMIC_TEMPLATES else [f"EXECUTE template not approved: {template!r}"]


def _static_statement(expr: Any) -> list[str]:
    """Reads, and the function's own bookkeeping rows, inserted with VALUES; and the UPDATE of
    the tables of DEFINER_UPDATES, always with its WHERE (F5-E6a)."""
    query = _expression_text(expr)
    try:
        statements = parse_sql(query) if query else ()
    except ParseError:
        return [f"statement does not parse: {query!r}"]
    problems = []
    for raw in statements:
        stmt = raw.stmt
        ctes = stmt.withClause.ctes if getattr(stmt, "withClause", None) else ()
        if any(not isinstance(cte.ctequery, pg.SelectStmt) for cte in ctes or ()):
            problems.append(f"WITH may not modify data in a SECURITY DEFINER function: {query!r}")
            continue
        if isinstance(stmt, pg.SelectStmt) and stmt.intoClause is None:
            continue
        if (
            isinstance(stmt, pg.InsertStmt)
            and (stmt.relation.schemaname, stmt.relation.relname) in DEFINER_INSERTS
            and not (stmt.onConflictClause or stmt.withClause or stmt.returningClause)
        ):
            continue
        if (
            isinstance(stmt, pg.UpdateStmt)
            and (stmt.relation.schemaname, stmt.relation.relname) in DEFINER_UPDATES
            and stmt.whereClause is not None
            and not (stmt.fromClause or stmt.withClause or stmt.returningClause)
        ):
            continue
        problems.append(f"statement not allowed in a SECURITY DEFINER function: {query!r}")
    return problems if statements else [f"empty statement: {query!r}"]


def _function_signature(names: Any, arguments: Any) -> str:
    """The signature as PostgreSQL writes it (``regprocedure``): ``market.f(bigint,text[])``,
    the same in the policy, the catalog of approved bodies and the live database."""
    qualified = ".".join(str(_string_value(name)) for name in names or ())
    types = []
    for argument in arguments or ():
        type_name = argument.argType if isinstance(argument, pg.FunctionParameter) else argument
        parts = [_string_value(name) for name in getattr(type_name, "names", None) or ()]
        name = str(parts[-1]) if parts else "?"
        name = SIGNATURE_TYPES.get(name, name)
        types.append(name + "[]" * len(getattr(type_name, "arrayBounds", None) or ()))
    return f"{qualified}({','.join(types)})"


def _check_migration_function(node: ast.FunctionDef) -> list[str]:
    messages: list[str] = []
    arguments = node.args
    if (
        node.decorator_list
        or arguments.posonlyargs
        or arguments.args
        or arguments.vararg
        or arguments.kwonlyargs
        or arguments.kwarg
    ):
        messages.append(f"{node.name}() must take no arguments and have no decorators")

    body = node.body[1:] if node.body and _is_docstring(node.body[0]) else node.body
    if node.name == "upgrade":
        if (
            len(body) != 1
            or not isinstance(body[0], ast.Expr)
            or ast.dump(body[0].value) != SIBLING_SQL_CALL
        ):
            messages.append(
                'upgrade() may only call execute_sql_file(Path(__file__).with_suffix(".sql"))'
            )
    elif not (
        len(body) == 1
        and isinstance(body[0], ast.Raise)
        and isinstance(body[0].exc, ast.Call)
        and isinstance(body[0].exc.func, ast.Name)
        and body[0].exc.func.id == "NotImplementedError"
        and all(isinstance(arg, ast.Constant) for arg in body[0].exc.args)
        and not body[0].exc.keywords
    ):
        messages.append("downgrade() may only raise NotImplementedError")
    return messages


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_constant_setting(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return value.value is None or isinstance(value.value, str)
    if isinstance(value, ast.Tuple | ast.List):
        return all(
            isinstance(item, ast.Constant) and isinstance(item.value, str) for item in value.elts
        )
    return False


def _role_name(role: pg.RoleSpec | None) -> str | None:
    if role is None or role.roletype != RoleSpecType.ROLESPEC_CSTRING:
        return None
    return role.rolename


def _string_value(node: object) -> str | None:
    if isinstance(node, pg.String):
        return node.sval
    return None


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


if __name__ == "__main__":
    sys.exit(main())
