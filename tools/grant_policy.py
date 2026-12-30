"""Grant policy of the migrations, derived from the role table of spec 02 §9.

Two layers:

* ``ALLOWED_GRANTS`` is the exact list of privileges the migrations may grant.
  ``tools/sql_guard.py`` rejects any other GRANT, and ``tests/db/test_privileges.py`` checks
  that the live database has exactly these privileges, no more and no fewer. A phase that
  needs a new grant adds it here in the same reviewed change as its migration.
* ``section_9_conflict()`` encodes the "No puede" column of §9, together with the related
  rules of §6.1 (only ``kbot_owner`` writes the limits) and §8 (no direct UPDATE or DELETE).
  ``check_policy()`` applies it to every entry of ``ALLOWED_GRANTS``, so the exact list
  itself cannot contradict the specification.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from kbot.db import roles

SCHEMA = "schema"
TABLE = "table"
FUNCTION = "function"
# F5-E1b: one column of one table, as "schema.table.column" (02 §5.8.6).
COLUMN = "column"

SCHEMA_PRIVILEGES = frozenset({"usage"})
TABLE_PRIVILEGES = frozenset({"select", "insert"})
FUNCTION_PRIVILEGES = frozenset({"execute"})
COLUMN_PRIVILEGES = frozenset({"update"})


@dataclass(frozen=True, order=True)
class Grant:
    role: str
    privilege: str
    kind: str
    target: str

    def __str__(self) -> str:
        return f"{self.privilege.upper()} on {self.kind} {self.target} to {self.role}"


# Phase 2, stage E2 (02 §3.8): the market tables, where kbot_ingest reads and inserts.
MARKET_TABLES = (
    "market.instruments",
    "market.risk_tiers",
    "market.data_quality_minute",
    "market.candles",
    "market.ws_candles",
    "market.exhausted_index_rebuilds",
    "market.data_gaps",
    "market.minute_status",
    "market.depth_slot_status",
    "market.depth_metrics",
    "market.depth_snapshots",
    "market.depth_late_books",
    "market.trading_seen_late",
    "market.late_ws_candles",
    "market.late_ws_repeats",
    "market.funding_rates",
    "market.universe_snapshots",
)

# Phase 2, stage E3 (02 §3.9): the twelve market tables partitioned by UTC day, and the
# tables of the historical archive.
PARTITIONED_TABLES = (
    "market.data_quality_minute",
    "market.candles",
    "market.ws_candles",
    "market.exhausted_index_rebuilds",
    "market.minute_status",
    "market.depth_slot_status",
    "market.depth_metrics",
    "market.depth_snapshots",
    "market.depth_late_books",
    "market.trading_seen_late",
    "market.late_ws_candles",
    "market.late_ws_repeats",
)
ARCHIVE_TABLES = (
    "market.archive_seals",
    "market.archive_generations",
    "market.archive_files",
    "market.archive_generation_states",
    "market.archive_retirements",
    # Phase 2, stage E4c-4b (02 §13.1, point 4): the proofs and the external status.
    "market.archive_proofs",
    "market.archive_external_status",
)
# kbot_archive writes the generations it publishes and the external status (by level, as the
# external verifier); seals, retirements and proofs are written only by the SECURITY DEFINER
# functions.
ARCHIVE_WRITABLE = frozenset(
    {
        "market.archive_generations",
        "market.archive_files",
        "market.archive_generation_states",
        "market.archive_external_status",
    }
)
# Phase 2, stage E4c-4b: the copies and the intentions of deleting a day copy, written only by
# their functions.
COPY_TABLES = (
    "market.backup_runs",
    "market.backup_run_ends",
    "market.day_copy_deletions",
    "market.day_copy_deletion_ends",
)
# The only SECURITY DEFINER functions, as PostgreSQL writes their signature (regprocedure):
# the three of 02 §3.9 (owner decision of 9 November 2026) and those of E4c-4b (02 §13.1,
# point 4). market.retire_day(date) is created by 0003 and dropped by 0005, which replaces it
# with the one bound to the generation.
PARTITION_FUNCTIONS = (
    "market.prepare_partitions()",
    "market.seal_day(date)",
    "market.retire_day(date)",
)
RETIRE_DAY = "market.retire_day(date,uuid)"
MAKE_ELIGIBLE = "market.make_eligible(uuid,text,text)"
REQUIRE_PROOF = "market.require_proof()"
BEGIN_COPY = "market.begin_backup_copy(text)"
END_COPY = "market.end_backup_copy(bigint,text,text[])"
AUTHORIZE_DELETION = "market.authorize_day_copy_deletion(text,date,text[],text[],uuid[],bigint)"
END_DELETION = "market.end_day_copy_deletion(bigint,text)"
PENDING_DELETIONS = "market.pending_day_copy_deletions(text)"
HAS_INTENT = "market.object_has_deletion_intent(text,text)"
DEFINER_FUNCTIONS = (
    *PARTITION_FUNCTIONS,
    MAKE_ELIGIBLE,
    REQUIRE_PROOF,
    RETIRE_DAY,
    BEGIN_COPY,
    END_COPY,
    AUTHORIZE_DELETION,
    END_DELETION,
    PENDING_DELETIONS,
    HAS_INTENT,
)
# Phase 5, stage F5-E1b (02 §5.8.6): the ledger. Its one writer is ledger.post_event, owned
# by kbot_fn_owner (F5E1-07), which nobody executes in F5-E1; the three trigger functions keep
# it insert-only, reject a posting to a closed account and check the whole group at commit.
# No service role has anything on these tables.
LEDGER_WRITTEN = (
    "ledger.events",
    "ledger.journal",
    "ledger.postings",
    "ledger.accounts",
    "ledger.closures",
)
LEDGER_READ = ("ledger.template_rules", "trading.paper_accounts")
LEDGER_INSERT_ONLY = ("trading.paper_accounts", *LEDGER_WRITTEN, "ledger.template_rules")
# The tables whose every new row queues the deferred check of the group of its event (F5E1-14).
LEDGER_GROUP_PARTS = ("ledger.events", "ledger.journal", "ledger.postings", "ledger.closures")
# SELECT ... FOR UPDATE requires UPDATE on at least one column; the trigger of the table
# rejects any UPDATE.
LOCK_COLUMN = "trading.paper_accounts.name"
POST_EVENT = "ledger.post_event(bigint,jsonb)"
FORBID_CHANGE = "ledger.forbid_change()"
REJECT_CLOSED = "ledger.reject_closed_posting()"
CHECK_GROUP = "ledger.check_group()"
LEDGER_FUNCTIONS = (FORBID_CHANGE, REJECT_CLOSED, CHECK_GROUP, POST_EVENT)
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, *LEDGER_FUNCTIONS)
# The functions given to kbot_fn_owner, each by the one migration that may do it.
FUNCTION_OWNED = {POST_EVENT: "migrations/versions/0006_ledger.sql"}
# Exactly what ledger.post_event needs (F5E1-07): nothing in config nor in other schemas, no
# CREATE and no other function. Its EXECUTE is the one of the owner of the function.
FUNCTION_OWNER_GRANTS: frozenset[Grant] = frozenset(
    {
        Grant(roles.FUNCTION_OWNER, "usage", SCHEMA, "ledger"),
        Grant(roles.FUNCTION_OWNER, "usage", SCHEMA, "trading"),
        *(Grant(roles.FUNCTION_OWNER, "select", TABLE, table) for table in LEDGER_WRITTEN),
        *(Grant(roles.FUNCTION_OWNER, "insert", TABLE, table) for table in LEDGER_WRITTEN),
        *(Grant(roles.FUNCTION_OWNER, "select", TABLE, table) for table in LEDGER_READ),
        Grant(roles.FUNCTION_OWNER, "update", COLUMN, LOCK_COLUMN),
        Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, POST_EVENT),
    }
)
# Phase 5, stage F5-E2b (02 §7.2.9): the results of the simulator. Insert-only; their five
# functions are of kbot_fn_owner, which nobody executes in F5-E2 (F5-E5 and F5-E6 grant them
# to svc-broker), and a trigger keeps each event of one result of its position.
SIM_TABLES = (
    "trading.sim_results",
    "trading.sim_evidence",
    "trading.sim_result_events",
    "trading.sim_classifications",
)
RECORD_RESULT = "trading.record_result(bigint,jsonb)"
LINK_EVENTS = "trading.link_events(bigint,uuid,text[])"
ADD_EVIDENCE = "trading.add_evidence(bigint,uuid,integer,text,text,timestamp with time zone)"
CLASSIFY_RESULT = "trading.classify_result(bigint,uuid,integer,jsonb)"
APPLY_CORRECTION = "trading.apply_correction(bigint,uuid,integer,integer,jsonb,jsonb)"
CHECK_RESULT_EVENT = "trading.check_result_event()"
SIM_OWNED = (RECORD_RESULT, LINK_EVENTS, ADD_EVIDENCE, CLASSIFY_RESULT, APPLY_CORRECTION)
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, CHECK_RESULT_EVENT, *SIM_OWNED)
FUNCTION_OWNED |= {name: "migrations/versions/0007_resultados.sql" for name in SIM_OWNED}
# What the five functions need besides what ledger.post_event needs: their four tables;
# and, as for it, the EXECUTE of their owner.
FUNCTION_OWNER_GRANTS |= frozenset(
    {
        *(Grant(roles.FUNCTION_OWNER, "select", TABLE, table) for table in SIM_TABLES),
        *(Grant(roles.FUNCTION_OWNER, "insert", TABLE, table) for table in SIM_TABLES),
        *(Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name) for name in SIM_OWNED),
    }
)
# Phase 5, stage F5-E3b (02 §7.3): the feed of the simulator. The recorder writes it and reads
# the interest; the archive prepares and prunes its four volume tables, partitioned by UTC day,
# through their two functions; two trigger functions keep each batch whole; and the interest
# and the holds have three functions of kbot_fn_owner, which nobody executes in F5-E3 (F5-E4
# and F5-E5 grant them).
FEED_PARTITIONED = (
    "market.feed_trades",
    "market.feed_marks",
    "market.feed_books",
    "market.feed_proofs",
)
FEED_WRITTEN = (
    "market.feed_batches",
    *FEED_PARTITIONED,
    "market.feed_disconnections",
    "market.feed_coverage",
    "market.feed_rest_checks",  # F5E3C2-02: the checks against the REST candles
)
FEED_INTEREST = "market.feed_interest"
FEED_HOLDS = "market.feed_holds"
FEED_TABLES = (*FEED_WRITTEN, FEED_INTEREST, FEED_HOLDS)
# The rows of a batch, each checked to enter before the row of its batch.
FEED_BATCH_ROWS = (*FEED_PARTITIONED, "market.feed_disconnections", "market.feed_coverage")
CHECK_FEED_ROW = "market.check_feed_row()"
CHECK_FEED_BATCH = "market.check_feed_batch()"
CHECK_FEED_COVERAGE = "market.check_feed_coverage()"
CHECK_FEED_REST_CHECK = "market.check_feed_rest_check()"
FEED_PREPARE = "market.feed_prepare_partitions()"
FEED_DROP_DAY = "market.feed_drop_day(date)"
FEED_INTEREST_SET = "market.feed_interest_set(text,text,text,text,boolean)"
FEED_HOLD_OPEN = "market.feed_hold_open(uuid,bigint)"
FEED_HOLD_CLOSE = "market.feed_hold_close(uuid)"
FEED_OWNED = (FEED_INTEREST_SET, FEED_HOLD_OPEN, FEED_HOLD_CLOSE)
DEFINER_FUNCTIONS = (
    *DEFINER_FUNCTIONS,
    CHECK_FEED_ROW,
    CHECK_FEED_BATCH,
    CHECK_FEED_COVERAGE,
    CHECK_FEED_REST_CHECK,
    FEED_PREPARE,
    FEED_DROP_DAY,
    *FEED_OWNED,
)
FUNCTION_OWNED |= {name: "migrations/versions/0008_alimento.sql" for name in FEED_OWNED}
# What the three functions need: the interest and the holds, and to read the coverage and the
# last book, proof and mark for the desde of a hold (F5E3-04); and the EXECUTE of their owner.
FUNCTION_OWNER_GRANTS |= frozenset(
    {
        Grant(roles.FUNCTION_OWNER, "usage", SCHEMA, "market"),
        *(Grant(roles.FUNCTION_OWNER, "select", TABLE, t) for t in (FEED_INTEREST, FEED_HOLDS)),
        *(Grant(roles.FUNCTION_OWNER, "insert", TABLE, t) for t in (FEED_INTEREST, FEED_HOLDS)),
        *(
            Grant(roles.FUNCTION_OWNER, "select", TABLE, table)
            for table in (
                "market.feed_coverage",
                "market.feed_books",
                "market.feed_proofs",
                "market.feed_marks",
            )
        ),
        *(Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name) for name in FEED_OWNED),
    }
)
# Phase 5, stage F5-E5a (02 §7.5): the transactional layer of the risk. Insert-only, written only
# by its functions, all of kbot_fn_owner; the services have EXECUTE on theirs and nobody on the
# common parts nor on those of the owner.
RISK_STATE_TABLES = (
    "ops.events",
    "ops.event_claims",
    "ops.event_results",
    "ops.event_resolutions",
    "ops.halt_flags",
    "ops.admin_requests",
    "trading.risk_evaluations",
    "trading.risk_states",
    "trading.risk_effects",
    "trading.owner_actions",
    "trading.owner_action_results",
    "trading.parameter_sets",
    "trading.parameter_captures",
)
# Part 2: intents, decisions, reservations, consumption and ends, positions and orders.
RISK_LIFE_TABLES = (
    "trading.intents",
    "trading.intent_refusals",
    "trading.risk_decisions",
    "trading.risk_reservations",
    "trading.paper_positions",
    "trading.position_states",
    "trading.consumptions",
    "trading.position_stops",
    "trading.sim_orders",
    "trading.close_reservations",
    "trading.reservation_ends",
)
# Part 3: the settlement and the bridge of an account, and the observations of the fees.
RISK_BOOKING_TABLES = (
    "trading.lots",
    "trading.close_reservation_moves",
    "trading.lot_events",
    "trading.stop_crossings",
    "trading.funding_bookings",
    "trading.components",
    "trading.component_events",
    "trading.stop_watermarks",
    "trading.life_releases",
    "trading.bridge_evaluations",
    "trading.bridge_signal_states",
    "trading.bridge_cursors",
    "trading.bridge_readings",
    "trading.bridge_effects",
)
RISK_FEE_TABLES = ("trading.fee_observations", "trading.fee_observation_pairs")
# Stage F5-E5c (02 §7.6.6): what the owner decides of a life.
RISK_OWNER_TABLES = (
    "trading.declared_inputs",
    "trading.result_resolutions",
    "trading.result_resolution_ends",
)
# Stage F5-E3e (02 §7.6.4): the lists that show a minute without trades, and those minutes. The
# recorder writes them, only through its function.
QUIET_TABLES = ("market.quiet_lists", "market.quiet_minutes")
RISK_TABLES = (
    *RISK_STATE_TABLES,
    *RISK_LIFE_TABLES,
    *RISK_BOOKING_TABLES,
    *RISK_FEE_TABLES,
    *RISK_OWNER_TABLES,
    *QUIET_TABLES,
)
TRADE_KNOWN = "market.trade_known(text,text,timestamp with time zone,bigint)"
RECORD_QUIET = "market.record_quiet(jsonb)"
LOCK_ACCOUNT = "trading.lock_account(bigint,text)"
ACCOUNT_IS_NEW = "trading.account_is_new(bigint)"
RECORD_EVALUATION = "trading.record_evaluation(bigint,jsonb)"
SET_HALT = "ops.set_halt(bigint,text,boolean,text)"
REGISTER_INTENT = "trading.register_intent(bigint,jsonb)"
FIND_INTENT = "trading.find_intent(bigint,text,text,text)"
REFUSE_INTENT = "trading.refuse_intent(bigint,text,text)"
AUTHORIZE = "trading.authorize(bigint,jsonb)"
CONSUME = "trading.consume(bigint,text,bigint)"
EXPIRE_RESERVATION = "trading.expire_reservation(bigint,uuid)"
CHECK_EXCLUSION = "trading.check_exclusion()"
CHECK_ONE_ANSWER = "trading.check_one_answer()"
CHECK_PENDING_CLOSE = "trading.check_pending_close()"
FUNDING_INSTANTS = (
    "trading.funding_instants(text,timestamp with time zone,timestamp with time zone)"
)
SETTLE_LOT = "trading.settle_lot(bigint,jsonb)"
RECORD_CROSSING = "trading.record_crossing(bigint,jsonb)"
BOOK_FUNDING = "trading.book_funding(bigint,jsonb)"
SETTLE_COMPONENT = "trading.settle_component(bigint,jsonb)"
RELEASE_LIFE = "trading.release_life(bigint,uuid)"
RECORD_BRIDGE = "trading.record_bridge(bigint,jsonb)"
CHECK_POSITION_STOP = "trading.check_position_stop()"
CHECK_CONSUMED_ALIVE = "trading.check_consumed_alive()"
CHECK_RELEASED = "trading.check_released()"
OWNER_ACTION = "trading.record_owner_action(bigint,jsonb)"
OWNER_HALT = "ops.owner_halt(bigint,boolean,text)"
RESOLVE_EVENT = "ops.resolve_event(uuid,text)"
RISK_OWNED = (
    "trading.assert_class(text)",
    LOCK_ACCOUNT,
    "trading.assert_lock(bigint,text[])",
    "ops.emit_event(bigint,text,text,text,text,text,text,uuid,text,boolean)",
    ACCOUNT_IS_NEW,
    "trading.write_evaluation(bigint,text,jsonb)",
    RECORD_EVALUATION,
    OWNER_ACTION,
    "ops.write_halt(bigint,text,boolean,text)",
    SET_HALT,
    OWNER_HALT,
    "ops.fail_event(uuid,integer,text)",
    "ops.claim_events(text,text,integer)",
    "ops.finish_event(uuid,integer,text,text)",
    RESOLVE_EVENT,
    "trading.is_dust(numeric,numeric,numeric,numeric,numeric)",
    "trading.last_bid(text,bigint,timestamp with time zone)",
    "trading.open_quantity(bigint,text)",
    "trading.pending_close(uuid)",
    "trading.reserved_cash(bigint,text)",
    "trading.intent_state(text)",
    "trading.intent_view(text)",
    "trading.release_reservation(bigint,uuid,text,text)",
    EXPIRE_RESERVATION,
    REGISTER_INTENT,
    FIND_INTENT,
    REFUSE_INTENT,
    AUTHORIZE,
    CONSUME,
    CHECK_EXCLUSION,
    CHECK_ONE_ANSWER,
    CHECK_PENDING_CLOSE,
    # part 3: the settlement, the bridge and the fees
    "trading.position_balance(bigint,text,text)",
    "trading.compete(timestamp with time zone,timestamp with time zone,bigint)",
    "trading.is_branch(timestamp with time zone[],text[],bigint)",
    "trading.breaks_cause(uuid)",
    "trading.in_order(bigint,text,timestamp with time zone,uuid)",
    FUNDING_INSTANTS,
    "trading.book_in_force(text,text,bigint,timestamp with time zone,bigint,"
    "timestamp with time zone,bigint)",
    "trading.check_known(timestamp with time zone,uuid,timestamp with time zone,"
    "timestamp with time zone,bigint,timestamp with time zone)",
    "trading.names_components(bigint,text,text)",
    "trading.add_to_result(bigint,text,text[],jsonb)",
    "trading.advance_watermark(bigint,timestamp with time zone)",
    "trading.settle_closes(bigint,text,uuid,text,text,numeric,numeric,timestamp with time zone)",
    "trading.write_crossing(bigint,timestamp with time zone,jsonb)",
    RECORD_CROSSING,
    "trading.start_life(bigint,timestamp with time zone,text,timestamp with time zone,"
    "boolean,jsonb)",
    "trading.request_hash(jsonb)",
    "trading.lot_view(uuid,text)",
    "trading.write_lot(bigint,timestamp with time zone,uuid,jsonb)",
    SETTLE_LOT,
    "trading.funding_view(bigint,text,timestamp with time zone)",
    "trading.supposed_mark(text,timestamp with time zone,boolean,bigint,timestamp with time zone)",
    "trading.write_funding(bigint,timestamp with time zone,uuid,jsonb,bigint)",
    BOOK_FUNDING,
    "trading.check_component_event(uuid,integer)",
    "trading.component_view(uuid)",
    SETTLE_COMPONENT,
    "trading.is_resolved(uuid,integer)",
    RELEASE_LIFE,
    RECORD_BRIDGE,
    "trading.record_fees(jsonb)",
    TRADE_KNOWN,
    RECORD_QUIET,
    CHECK_POSITION_STOP,
    CHECK_CONSUMED_ALIVE,
    CHECK_RELEASED,
)
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, *RISK_OWNED)
FUNCTION_OWNED |= {name: "migrations/versions/0009_riesgo.sql" for name in RISK_OWNED}
# FOR UPDATE on an event, the common lock of its claims and its ends (F5E5-13).
EVENT_LOCK_COLUMN = "ops.events.event_id"
FUNCTION_OWNER_GRANTS |= frozenset(
    {
        Grant(roles.FUNCTION_OWNER, "usage", SCHEMA, "ops"),
        *(Grant(roles.FUNCTION_OWNER, "select", TABLE, table) for table in RISK_TABLES),
        *(Grant(roles.FUNCTION_OWNER, "insert", TABLE, table) for table in RISK_TABLES),
        # what says that a minute had trades (§7.6.4)
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.data_quality_minute"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.ws_candles"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.late_ws_candles"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.trading_seen_late"),
        Grant(roles.FUNCTION_OWNER, "update", COLUMN, EVENT_LOCK_COLUMN),
        # what a consumption or a lot reads of the market (§7.5.7, §7.5.9)
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.instruments"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.feed_batches"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.feed_disconnections"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.funding_rates"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.feed_trades"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.candles"),
        # the instrument of a signal, which is fed while it is pending (§7.3.3)
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "trading.signals"),
        *(Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name) for name in RISK_OWNED),
    }
)
# Phase 5, stage F5-E6a (02 §7.7): what the processes keep. The same conditions: written only by
# its functions, of kbot_fn_owner. Two tables are updated in place, and by nobody else.
PROCESS_INSERT_ONLY = (
    "ops.sessions",
    "ops.startups",
    "trading.account_rounds",
    "trading.late_crossings",
    "ops.watchdog_actions",
    "ops.watchdog_action_states",
    "ops.telegram_outbox",
    "trading.crossings",
    "trading.step_times",
    "trading.step_confirmations",
    "trading.result_objections",
)
PROCESS_UPDATED = {
    "ops.heartbeats": ("run_id", "number", "beat_at", "state"),
    "trading.life_steps": (
        "batch_id",
        "processed_until",
        "exhausted",
        "settled",
        "worst_known",
        "open_ends",
        "recorded_at",
    ),
}
PROCESS_TABLES = (*PROCESS_INSERT_ONLY, *PROCESS_UPDATED)
IS_HALF_SETTLED = "trading.is_half_settled(bigint)"
BEGIN_SESSION = "ops.begin_session(bigint,text)"
BEAT = "ops.beat(bigint,text)"
RECORD_STARTUP = "ops.record_startup(bigint,boolean,text)"
RAISE_ALERT = "ops.raise_alert(bigint,text,text,text,text)"
RECORD_STEP = (
    "trading.record_step(bigint,uuid,bigint,timestamp with time zone,boolean,numeric,integer)"
)
ASK_RESOLUTION = "trading.ask_resolution(bigint,jsonb)"
DECLARE_INPUT = "trading.declare_input(bigint,jsonb)"
APPLY_RESOLUTION = "trading.apply_resolution(bigint,text,bigint,jsonb)"
SUPERVISE = "trading.supervise(bigint,bigint,timestamp with time zone)"
RECORD_TIMES = "trading.record_times(bigint,uuid,bigint,jsonb)"
CONFIRM_STEP = "trading.confirm_step(bigint,uuid,bigint,timestamp with time zone)"
AFTER_BOOKING = "trading.after_booking()"
CLAIM_EVENTS = "ops.claim_events(text,text,integer)"
DELIVER_ALERT = "ops.deliver_alert(uuid,integer)"
WATCHDOG_ACT = "ops.watchdog_act(bigint,text,text)"
UNSEEN_BREACHES = "ops.unseen_breaches(bigint,text[],timestamp with time zone)"
WATCHDOG_CONFLICT = "ops.watchdog_conflict(bigint,text,text)"
RESOLVE_WATCHDOG = "ops.resolve_watchdog(bigint,text,text)"
# What the archiver does with the feed (§7.6.6): it looks at each day, and prunes one only by the
# function that looks at it once more. That one is of kbot_owner, the owner of the partitions.
OBJECT_RESULTS = "market.object_results(date)"
FEED_PRUNE_DAY = "market.feed_prune_day(date)"
INGEST_FEES = ("market.record_fees(jsonb)", "market.last_fees()")
INGEST_EXECUTABLE = (*INGEST_FEES, RECORD_QUIET)
PROCESS_OWNED = (
    "ops.calling_service()",
    "ops.assert_session(bigint,text)",
    IS_HALF_SETTLED,
    "trading.open_round(bigint,text)",
    BEGIN_SESSION,
    BEAT,
    RECORD_STARTUP,
    RAISE_ALERT,
    AFTER_BOOKING,
    RECORD_STEP,
    "trading.late_crossing(bigint,timestamp with time zone,text,text,timestamp with time zone)",
    "trading.note_crossing(bigint,timestamp with time zone,text,text,text,"
    "timestamp with time zone,boolean)",
    "trading.path_result(timestamp with time zone,timestamp with time zone,integer,"
    "timestamp with time zone[],timestamp with time zone)",
    "trading.judge_step(uuid,bigint)",
    RECORD_TIMES,
    CONFIRM_STEP,
    SUPERVISE,
    "ops.applied_action(bigint)",
    "ops.assert_repeated(text,text,jsonb)",
    "ops.move_action(text,text,text,uuid,timestamp with time zone)",
    UNSEEN_BREACHES,
    WATCHDOG_ACT,
    WATCHDOG_CONFLICT,
    RESOLVE_WATCHDOG,
    DELIVER_ALERT,
    *INGEST_FEES,
    "trading.declared_view(text)",
    "trading.resolution_view(text,timestamp with time zone)",
    ASK_RESOLUTION,
    DECLARE_INPUT,
    "trading.is_up_to_date(uuid,bigint,timestamp with time zone)",
    APPLY_RESOLUTION,
    OBJECT_RESULTS,
)
# Of kbot_owner, that owns the sequence that it reads: nobody has any right on it (F5E6A-01).
THIS_CONNECTION = "ops.this_connection()"
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, *PROCESS_OWNED, THIS_CONNECTION, FEED_PRUNE_DAY)
FUNCTION_OWNED |= {name: "migrations/versions/0010_procesos.sql" for name in PROCESS_OWNED}
# F5-K1b (02 §7.10.3): of which exchange a database is, a row of the migration that the recorder
# checks at its start; and the trigger that opens no account where it is not KuCoin's.
EXCHANGE = "market.exchange"
REJECT_FOREIGN_ACCOUNT = "trading.reject_foreign_account()"
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, REJECT_FOREIGN_ACCOUNT)
FUNCTION_OWNED |= {REJECT_FOREIGN_ACCOUNT: "migrations/versions/0011_kraken.sql"}
# F5-K2a (02 §7.12): the currency of the entries (KS5), the exchange of the parameters (KS6, in the
# place of the one above) and the candle that executes a target (KS3).
KRAKEN_SIM_MIGRATION = "migrations/versions/0012_kraken_simulado.sql"
CHECK_CURRENCY = "ledger.check_currency()"
REJECT_FOREIGN_PARAMETERS = "trading.reject_foreign_parameters()"
CHECK_TARGET_CANDLE = "trading.check_target_candle()"
SIM_OWNED = (CHECK_CURRENCY, REJECT_FOREIGN_PARAMETERS, CHECK_TARGET_CANDLE)
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, *SIM_OWNED)
FUNCTION_OWNED |= {name: KRAKEN_SIM_MIGRATION for name in SIM_OWNED}
# With another body from a later migration on, that writes it with CREATE OR REPLACE: the owner and
# the rights stay as they were.
REPLACED_FUNCTIONS = {
    "trading.release_reservation(bigint,uuid,text,text)": KRAKEN_SIM_MIGRATION,
    "trading.write_funding(bigint,timestamp with time zone,uuid,jsonb,bigint)": (
        KRAKEN_SIM_MIGRATION
    ),
}
FUNCTION_OWNER_GRANTS |= frozenset(
    {
        *(
            Grant(roles.FUNCTION_OWNER, privilege, TABLE, table)
            for privilege in ("select", "insert")
            for table in PROCESS_TABLES
        ),
        *(
            Grant(roles.FUNCTION_OWNER, "update", COLUMN, f"{table}.{column}")
            for table, columns in PROCESS_UPDATED.items()
            for column in columns
        ),
        *(
            Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name)
            for name in (*PROCESS_OWNED, THIS_CONNECTION)
        ),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, EXCHANGE),
        *(Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name) for name in SIM_OWNED),
        # what decides a life, besides what its other functions already read (§7.6.6)
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.minute_status"),
        Grant(roles.FUNCTION_OWNER, "select", TABLE, "market.feed_rest_checks"),
    }
)
# Stage F5-E7a (02 §7.8): what the simulated account needs. The turns of an account, that give
# its rows their order; the hold of the owner on the feed; and the opening of the account.
NEXT_TURN = "trading.next_turn()"
THIS_TURN = "trading.this_turn()"
NOTE_STEP = "trading.note_step()"  # a trigger of trading.life_steps
FEED_KEEP = "market.feed_keep(uuid,timestamp with time zone)"
FEED_KEEP_END = "market.feed_keep_end(uuid)"
OPEN_ACCOUNT = "trading.open_account(text,numeric)"
TURN_FUNCTIONS = (NEXT_TURN, THIS_TURN, NOTE_STEP, FEED_KEEP, FEED_KEEP_END, OPEN_ACCOUNT)
ACCOUNT_TURNS = "trading.account_turns"
TURN_UPDATED = {ACCOUNT_TURNS: ("last", "transaction", "told")}
FEED_TURNS = "market.feed_turns"  # by days, prepared and pruned with the volume of the feed
TURN_TABLES = (ACCOUNT_TURNS, FEED_TURNS)
# The tables whose rows are of an account and are written by who does not take it, or of none.
WITHOUT_TURN = frozenset(
    {
        "ops.event_claims",
        "ops.event_results",
        "ops.event_resolutions",
        "ops.telegram_outbox",
        "trading.fee_observations",
        "trading.fee_observation_pairs",
        "trading.step_confirmations",
    }
)
WITH_TURN = tuple(
    name
    for name in (
        "ledger.accounts",
        *LEDGER_GROUP_PARTS,
        *SIM_TABLES,
        *RISK_TABLES,
        *PROCESS_INSERT_ONLY,
    )
    if not name.startswith("market.") and name not in WITHOUT_TURN
)
SIMULADO = "migrations/versions/0013_simulado.sql"
DEFINER_FUNCTIONS = (*DEFINER_FUNCTIONS, *TURN_FUNCTIONS)
FUNCTION_OWNED |= dict.fromkeys(TURN_FUNCTIONS, SIMULADO)
FUNCTION_OWNER_GRANTS |= frozenset(
    {
        *(
            Grant(roles.FUNCTION_OWNER, privilege, TABLE, table)
            for privilege in ("select", "insert")
            for table in TURN_TABLES
        ),
        *(
            Grant(roles.FUNCTION_OWNER, "update", COLUMN, f"{ACCOUNT_TURNS}.{column}")
            for column in TURN_UPDATED[ACCOUNT_TURNS]
        ),
        Grant(roles.FUNCTION_OWNER, "insert", TABLE, "trading.paper_accounts"),
        *(Grant(roles.FUNCTION_OWNER, "execute", FUNCTION, name) for name in TURN_FUNCTIONS),
    }
)
RISK_EXECUTABLE = frozenset(
    {
        BEGIN_SESSION,
        BEAT,
        IS_HALF_SETTLED,
        RECORD_STARTUP,
        RAISE_ALERT,
        LOCK_ACCOUNT,
        ACCOUNT_IS_NEW,
        RECORD_EVALUATION,
        SET_HALT,
        REGISTER_INTENT,
        FIND_INTENT,
        REFUSE_INTENT,
        AUTHORIZE,
        EXPIRE_RESERVATION,
        RECORD_BRIDGE,
        WATCHDOG_CONFLICT,
    }
)
BROKER_EXECUTABLE = frozenset(
    {
        BEGIN_SESSION,
        BEAT,
        RAISE_ALERT,
        RECORD_STEP,
        RECORD_TIMES,
        CONFIRM_STEP,
        SUPERVISE,
        APPLY_RESOLUTION,
        LOCK_ACCOUNT,
        REGISTER_INTENT,
        CONSUME,
        EXPIRE_RESERVATION,
        FUNDING_INSTANTS,
        SETTLE_LOT,
        RECORD_CROSSING,
        BOOK_FUNDING,
        SETTLE_COMPONENT,
        RELEASE_LIFE,
        ADD_EVIDENCE,
        CLASSIFY_RESULT,
        APPLY_CORRECTION,
    }
)
WATCHDOG_EXECUTABLE = frozenset(
    {
        BEGIN_SESSION,
        BEAT,
        RAISE_ALERT,
        LOCK_ACCOUNT,
        ACCOUNT_IS_NEW,
        IS_HALF_SETTLED,
        UNSEEN_BREACHES,
        WATCHDOG_ACT,
        CLAIM_EVENTS,
        DELIVER_ALERT,
    }
)
# What the services read (§7.5.11): the photo of the risk, and what the simulator needs. The
# broker reads neither the outbox nor the states of the risk.
SERVICE_READS = (
    "ops.sessions",
    "ops.heartbeats",
    "trading.account_rounds",
    "trading.life_steps",
    "trading.late_crossings",
    "trading.paper_accounts",
    *LEDGER_WRITTEN,
    *SIM_TABLES,
    *RISK_LIFE_TABLES,
    *RISK_BOOKING_TABLES,
    *RISK_OWNER_TABLES,
    *RISK_FEE_TABLES,
    *FEED_TABLES,
    "market.instruments",
    "market.risk_tiers",
    "market.candles",
    "market.funding_rates",
    # whose base it is, that a process looks at before it acts (KI1), and how its candles open
    EXCHANGE,
)
# F5-E2d (§7.6.4): the credited minutes without trades and what denies one. The broker reads
# them for its crossings and the bridge for the progress of its last price.
CREDIT_READS = (
    "market.quiet_minutes",
    "market.data_quality_minute",
    "market.ws_candles",
    "market.late_ws_candles",
    "market.trading_seen_late",
)
# The bridge, which svc-risk runs, reads the signals and the state of each minute (§7.4.2).
RISK_READS = (
    *SERVICE_READS,
    *RISK_STATE_TABLES,
    "ops.startups",
    "ops.watchdog_actions",
    "ops.watchdog_action_states",
    "trading.signals",
    "market.minute_status",
    *CREDIT_READS,
)
# The photo of the account, which the watchdog evaluates by itself, and how the others are
# (§7.7.7): what ``kbot.capa.foto`` names, and no more.
WATCHDOG_READS = (
    "ledger.accounts",
    "ledger.closures",
    "ledger.events",
    "ledger.journal",
    "ledger.postings",
    "market.candles",
    EXCHANGE,
    "market.feed_batches",
    "market.feed_books",
    "market.feed_coverage",
    "market.feed_marks",
    "market.feed_trades",
    "market.funding_rates",
    "market.instruments",
    "market.risk_tiers",
    "ops.event_resolutions",
    "ops.event_results",
    "ops.events",
    "ops.halt_flags",
    "ops.heartbeats",
    "ops.sessions",
    "ops.watchdog_action_states",
    "ops.watchdog_actions",
    "trading.bridge_evaluations",
    "trading.close_reservation_moves",
    "trading.close_reservations",
    "trading.consumptions",
    "trading.fee_observation_pairs",
    "trading.fee_observations",
    "trading.life_releases",
    "trading.paper_accounts",
    "trading.paper_positions",
    "trading.parameter_captures",
    "trading.parameter_sets",
    "trading.position_states",
    "trading.position_stops",
    "trading.reservation_ends",
    "trading.result_resolution_ends",
    "trading.result_resolutions",
    "trading.risk_evaluations",
    "trading.risk_reservations",
    "trading.risk_states",
    "trading.sim_evidence",
    "trading.sim_orders",
    "trading.sim_results",
    "trading.stop_crossings",
    "trading.stop_watermarks",
)
# The broker reads besides the signal of a life, the set that sized it, and the state of each
# minute and of each interval of the books that a result rests on (§7.2.7).
BROKER_READS = (
    *SERVICE_READS,
    "trading.step_times",
    "trading.step_confirmations",
    "trading.parameter_sets",
    "trading.signals",
    "market.minute_status",
    *CREDIT_READS,
    "market.late_ws_repeats",
    "market.depth_slot_status",
    "market.depth_late_books",
)
# The procedure of the owner (02 §7.5.14, F5E5A-01): kbot_owner owns the tables and not these
# functions, so it needs their EXECUTE, granted after their change of owner. No service has it
# (but the lock, that each takes with its own class).
OWNER_EXECUTABLE = frozenset(
    {
        LOCK_ACCOUNT,
        OWNER_ACTION,
        OWNER_HALT,
        RESOLVE_EVENT,
        RESOLVE_WATCHDOG,
        ASK_RESOLUTION,
        DECLARE_INPUT,
        OBJECT_RESULTS,  # from the pruning, that it owns
        FEED_KEEP,
        FEED_KEEP_END,
        OPEN_ACCOUNT,
    }
)
OWNER_GRANTS = frozenset(Grant(roles.OWNER, "execute", FUNCTION, n) for n in OWNER_EXECUTABLE)
# Dropped by a later migration: they stay in the list above for the migration that created
# them, and are not in the live database.
DROPPED_FUNCTIONS = {
    "market.retire_day(date)": "migrations/versions/0005_elegibilidad.sql",
    FEED_DROP_DAY: "migrations/versions/0010_procesos.sql",
    REJECT_FOREIGN_ACCOUNT: KRAKEN_SIM_MIGRATION,
}
# Dropped by a later migration that creates them again, with another body. The one of before is
# in RETIRED_BODIES of the guard, for the migrations until then.
REMADE_FUNCTIONS = {FEED_PREPARE: SIMULADO, FEED_PRUNE_DAY: SIMULADO, SUPERVISE: SIMULADO}
# Who executes what: kbot_archive never retires (E4C4-19); kbot_retire only retires;
# kbot_upload only the four functions of the deletions of the bucket; kbot_backup those and
# its two of the copies. Nobody executes the trigger function.
ARCHIVE_EXECUTABLE = frozenset(
    {
        "market.prepare_partitions()",
        "market.seal_day(date)",
        MAKE_ELIGIBLE,
        FEED_PREPARE,
        FEED_DROP_DAY,  # until 0010
        OBJECT_RESULTS,
        FEED_PRUNE_DAY,
    }
)
RETIRE_EXECUTABLE = frozenset({RETIRE_DAY})
UPLOAD_EXECUTABLE = frozenset({AUTHORIZE_DELETION, END_DELETION, PENDING_DELETIONS, HAS_INTENT})
BACKUP_EXECUTABLE = UPLOAD_EXECUTABLE | {BEGIN_COPY, END_COPY}
EXECUTABLE = {
    roles.ARCHIVE: ARCHIVE_EXECUTABLE,
    roles.RETIRE: RETIRE_EXECUTABLE,
    roles.UPLOAD: UPLOAD_EXECUTABLE,
    roles.BACKUP: BACKUP_EXECUTABLE,
    "kbot_risk": RISK_EXECUTABLE,
    "kbot_watchdog": WATCHDOG_EXECUTABLE,
    "kbot_broker": BROKER_EXECUTABLE,
    "kbot_ingest": frozenset(INGEST_EXECUTABLE),
}
# Phase 3, stage F3-E5b (02 §12.6.3; F3-A10): svc-strategy reads the recorded candles, the
# instruments, the universe and the approved versions, and inserts signals. Nothing else.
STRATEGY_READS = (
    "market.candles",
    "market.instruments",
    "market.universe_snapshots",
    "config.strategy_versions",
    EXCHANGE,
)
# §9: kbot_strategy inserts signals. The intents are written by the functions of 02 §7.5.6.
STRATEGY_WRITABLE = frozenset({"trading.signals"})

ALLOWED_GRANTS: frozenset[Grant] = frozenset(
    {
        # Risk applies the DM limits and the watchdog checks them (02 §6.1).
        Grant("kbot_risk", "usage", SCHEMA, "config"),
        Grant("kbot_risk", "select", TABLE, "config.risk_limits"),
        Grant("kbot_watchdog", "usage", SCHEMA, "config"),
        Grant("kbot_watchdog", "select", TABLE, "config.risk_limits"),
        # The transactional layer of the risk (02 §7.5.11): only through its functions.
        *(
            Grant(role, "usage", SCHEMA, schema)
            for role in ("kbot_risk", "kbot_watchdog")
            for schema in ("trading", "ops")
        ),
        *(Grant("kbot_risk", "execute", FUNCTION, name) for name in RISK_EXECUTABLE),
        *(Grant("kbot_watchdog", "execute", FUNCTION, name) for name in WATCHDOG_EXECUTABLE),
        Grant("kbot_broker", "usage", SCHEMA, "trading"),
        Grant("kbot_broker", "usage", SCHEMA, "ops"),  # its session and its beats (§7.7)
        *(Grant("kbot_broker", "execute", FUNCTION, name) for name in BROKER_EXECUTABLE),
        *(
            Grant(role, "usage", SCHEMA, schema)
            for role in ("kbot_risk", "kbot_broker", "kbot_watchdog")
            for schema in ("ledger", "market")
        ),
        *(Grant("kbot_risk", "select", TABLE, table) for table in RISK_READS),
        *(Grant("kbot_watchdog", "select", TABLE, table) for table in WATCHDOG_READS),
        *(Grant("kbot_broker", "select", TABLE, table) for table in BROKER_READS),
        # svc-ingest records market data: SELECT and INSERT only, never UPDATE or DELETE.
        Grant("kbot_ingest", "usage", SCHEMA, "market"),
        *(Grant("kbot_ingest", "select", TABLE, table) for table in MARKET_TABLES),
        *(Grant("kbot_ingest", "insert", TABLE, table) for table in MARKET_TABLES),
        # It reads the seals so as not to write late evidence of a sealed day (02 §3.9).
        Grant("kbot_ingest", "select", TABLE, "market.archive_seals"),
        Grant("kbot_ingest", "select", TABLE, EXCHANGE),
        # The feed of the simulator (02 §7.3, F5-E3b): it writes it and reads the interest.
        *(Grant("kbot_ingest", "select", TABLE, table) for table in FEED_WRITTEN),
        *(Grant("kbot_ingest", "insert", TABLE, table) for table in FEED_WRITTEN),
        Grant("kbot_ingest", "select", TABLE, FEED_INTEREST),
        # The minutes without trades that are not credited yet (02 §7.6.4).
        Grant("kbot_ingest", "select", TABLE, "market.quiet_minutes"),
        # The daily capture of the fees (02 §7.7.9), without any right on trading (§9), and those
        # minutes.
        *(Grant("kbot_ingest", "execute", FUNCTION, name) for name in INGEST_EXECUTABLE),
        # svc-archive (02 §3.9): reads what it archives, publishes its generations, and
        # prepares and seals partitions only through its two functions.
        Grant("kbot_archive", "usage", SCHEMA, "market"),
        *(
            Grant("kbot_archive", "select", TABLE, table)
            for table in (*PARTITIONED_TABLES, *ARCHIVE_TABLES)
        ),
        *(Grant("kbot_archive", "insert", TABLE, table) for table in ARCHIVE_WRITABLE),
        *(
            Grant("kbot_archive", "execute", FUNCTION, name)
            for name in ARCHIVE_EXECUTABLE - DROPPED_FUNCTIONS.keys()
        ),
        # The retirement (02 §13.1, point 4, E4c-4b): reads, and retires through its function.
        Grant("kbot_retire", "usage", SCHEMA, "market"),
        *(
            Grant("kbot_retire", "select", TABLE, table)
            for table in (*PARTITIONED_TABLES, *ARCHIVE_TABLES, *COPY_TABLES)
        ),
        *(Grant("kbot_retire", "execute", FUNCTION, name) for name in RETIRE_EXECUTABLE),
        # The upload and the backups: only their functions (E4c-4b, point 7).
        Grant("kbot_upload", "usage", SCHEMA, "market"),
        *(Grant("kbot_upload", "execute", FUNCTION, name) for name in UPLOAD_EXECUTABLE),
        Grant("kbot_backup", "usage", SCHEMA, "market"),
        *(Grant("kbot_backup", "execute", FUNCTION, name) for name in BACKUP_EXECUTABLE),
        # Whose base it is, before they act (02 §7.11.2, KI1); kbot_backup reads it all already.
        *(
            Grant(role, "select", TABLE, EXCHANGE)
            for role in ("kbot_archive", "kbot_retire", "kbot_upload")
        ),
        # svc-strategy (02 §12.6.3): reads, and inserts its signals.
        *(Grant("kbot_strategy", "usage", SCHEMA, s) for s in ("market", "trading", "config")),
        *(Grant("kbot_strategy", "select", TABLE, table) for table in STRATEGY_READS),
        Grant("kbot_strategy", "insert", TABLE, "trading.signals"),
        # The ledger (02 §5.8.6): only the owner of ledger.post_event.
        *FUNCTION_OWNER_GRANTS,
        # The procedure of the owner (02 §7.5.11): four functions of kbot_fn_owner.
        *OWNER_GRANTS,
    }
)

# §9 "No puede": schemas these roles must never touch.
FORBIDDEN_SCHEMAS = {
    "kbot_ingest": frozenset({"trading", "news", "config"}),
    "kbot_news": frozenset({"trading"}),
}
# §9: only kbot_risk approves (risk decisions, risk reservations and approved orders, 02 §1.3).
APPROVAL_TABLES = frozenset(
    {"trading.risk_decisions", "trading.risk_reservations", "trading.approved_orders"}
)
# §9: kbot_risk cannot execute (orders, fills, positions and the ledger, 02 §1.3).
EXECUTION_TABLES = frozenset(
    {"trading.paper_orders", "trading.paper_fills", "trading.paper_positions"}
)
# §9: kbot_telegram reads and requests a pause; it can do nothing else.
TELEGRAM_WRITABLE = frozenset({"ops.admin_requests"})


def section_9_conflict(grant: Grant) -> str | None:
    """Return why ``grant`` contradicts spec 02 §9, or None when it does not."""
    schema = grant.target.split(".", 1)[0]
    writes = grant.kind == TABLE and grant.privilege != "select"

    if grant.role == roles.FUNCTION_OWNER:
        if grant in FUNCTION_OWNER_GRANTS:
            return None
        return "kbot_fn_owner has only what its functions need (02 §5.8.6 and §7.2.9)"
    if grant.role == roles.OWNER:
        if grant in OWNER_GRANTS:
            return None
        return "kbot_owner has only the functions of its procedure (02 §7.5.11)"
    if grant.role not in roles.LOGIN_ROLES:
        return f"{grant.role} is not a login role and receives no grants"
    if grant.kind == COLUMN:
        return f"{grant.role} has no privilege on a column (02 §5.8.6)"
    if writes and (schema == "ledger" or grant.target in LEDGER_READ):
        return "only ledger.post_event writes the ledger and the paper accounts (02 §5.8.6)"
    if grant.kind == FUNCTION and grant.target not in EXECUTABLE.get(grant.role, frozenset()):
        if grant.role == roles.ARCHIVE and grant.target == RETIRE_DAY:
            return "kbot_archive cannot retire: only kbot_retire does (E4C4-19)"
        return f"{grant.role} cannot execute {grant.target} (02 §3.9 and §13.1, point 4)"
    if grant.role == roles.BACKUP and not (
        grant.kind == FUNCTION or (grant.kind, grant.target) == (SCHEMA, "market")
    ):
        return "kbot_backup reads through pg_read_all_data only and never writes"
    if grant.role in (roles.RETIRE, roles.UPLOAD) and (schema != "market" or writes):
        return f"{grant.role} only reads market and executes its functions (E4c-4b)"
    if grant.role == roles.UPLOAD and grant.kind == TABLE and grant.target != EXCHANGE:
        return "kbot_upload reads only whose base it is, and what its functions return (E4c-4b)"
    if grant.role == roles.ARCHIVE:
        if schema != "market":
            return "kbot_archive has nothing outside market (02 §3.9)"
        if writes and grant.target not in ARCHIVE_WRITABLE:
            return f"kbot_archive only writes its archive tables, not {grant.target}"
    if schema in FORBIDDEN_SCHEMAS.get(grant.role, frozenset()):
        return f"§9: {grant.role} has nothing in {schema}"
    if writes and grant.target in (*RISK_TABLES, *PROCESS_TABLES):
        return f"only the functions of 02 §7.5 and §7.7 write {grant.target}, not {grant.role}"
    if writes and grant.target == EXCHANGE:
        return "only its migration writes market.exchange (02 §7.10.3)"
    if writes and schema == "config":
        return "only kbot_owner writes config, through migrations (§6.1)"
    if writes and grant.target in APPROVAL_TABLES and grant.role != "kbot_risk":
        return f"§9: only kbot_risk approves; {grant.role} cannot write {grant.target}"
    if (
        writes
        and grant.role == "kbot_risk"
        and (grant.target in EXECUTION_TABLES or schema == "ledger")
    ):
        return f"§9: kbot_risk cannot execute; it cannot write {grant.target}"
    if writes and grant.role == "kbot_telegram" and grant.target not in TELEGRAM_WRITABLE:
        return f"§9: kbot_telegram may only request a pause, not write {grant.target}"
    if writes and grant.role == "kbot_strategy" and grant.target not in STRATEGY_WRITABLE:
        return f"§9: kbot_strategy only inserts signals and intents, not {grant.target}"
    return None


# What a migration granted over a function that a later one dropped: the guard admits it there, and
# no base at the last head has it.
DROPPED_GRANTS: frozenset[Grant] = frozenset(
    Grant(role, "execute", FUNCTION, name)
    for role, names in EXECUTABLE.items()
    for name in names & DROPPED_FUNCTIONS.keys()
)


def check_policy(grants: Iterable[Grant] = ALLOWED_GRANTS) -> list[str]:
    """Problems in a grant list: malformed entries or entries that contradict §9."""
    problems: list[str] = []
    for grant in sorted(grants):
        schema = grant.target.split(".", 1)[0]
        if schema not in roles.SCHEMAS:
            problems.append(f"{grant}: not a project schema")
        if grant.kind == SCHEMA and (
            grant.privilege not in SCHEMA_PRIVILEGES or "." in grant.target
        ):
            problems.append(f"{grant}: malformed schema grant")
        elif grant.kind == TABLE and (
            grant.privilege not in TABLE_PRIVILEGES or grant.target.count(".") != 1
        ):
            problems.append(f"{grant}: malformed table grant")
        elif grant.kind == FUNCTION and (
            grant.privilege not in FUNCTION_PRIVILEGES or grant.target not in DEFINER_FUNCTIONS
        ):
            problems.append(f"{grant}: malformed function grant")
        elif grant.kind == COLUMN and (
            grant.privilege not in COLUMN_PRIVILEGES or grant.target.count(".") != 2
        ):
            problems.append(f"{grant}: malformed column grant")
        elif grant.kind not in {SCHEMA, TABLE, FUNCTION, COLUMN}:
            problems.append(f"{grant}: unknown object kind")
        conflict = section_9_conflict(grant)
        if conflict:
            problems.append(f"{grant}: {conflict}")
    return problems
