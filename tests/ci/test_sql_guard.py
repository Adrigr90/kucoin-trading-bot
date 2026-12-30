"""SQL whitelist analyzer (spec 02 §9, B20) and the first case of acceptance test F1-A8.

F1-A8 (case 1): the CI rejects a statement outside the whitelist.
B20: a pglast version with the PostgreSQL 18 grammar parses every migration.
"""

from __future__ import annotations

from pathlib import Path

import pglast
import pytest

from tools import grant_policy
from tools.sql_guard import (
    check_migration_module,
    check_migration_sql,
    check_repository,
    check_roles_sql,
)


def test_b20_pglast_uses_the_postgresql_18_grammar() -> None:
    major, _minor = pglast.parser.get_postgresql_version()
    assert major == 18
    # Virtual generated columns are new in PostgreSQL 18; older grammars reject them.
    pglast.parse_sql("CREATE TABLE t (a int, b int GENERATED ALWAYS AS (a * 2) VIRTUAL)")


def test_the_repository_sql_is_inside_the_whitelist(repo_root: Path) -> None:
    assert [str(problem) for problem in check_repository(repo_root)] == []


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER SYSTEM SET listen_addresses = '*';",
        "DO $$ BEGIN NULL; END $$;",
        "CREATE ROLE kbot_ingest LOGIN PASSWORD 'secret';",
        "CREATE ROLE kbot_ingest LOGIN;",
        "CREATE ROLE kbot_ingest PASSWORD NULL;",
        "CREATE ROLE kbot_ingest LOGIN PASSWORD NULL SUPERUSER;",
        "CREATE ROLE kbot_ingest LOGIN PASSWORD NULL CREATEROLE;",
        "CREATE USER kbot_ingest PASSWORD NULL;",
        "CREATE ROLE intruder LOGIN PASSWORD NULL;",
        "ALTER ROLE kbot_ingest SET search_path = public;",
        "ALTER ROLE kbot_ingest PASSWORD 'secret';",
        "GRANT pg_write_all_data TO kbot_ingest;",
        "GRANT pg_read_all_data TO kbot_web;",
        "GRANT CONNECT ON DATABASE kbot TO PUBLIC;",
        "GRANT CREATE ON DATABASE kbot TO kbot_ingest;",
        "CREATE DATABASE other OWNER kbot_owner;",
        "COPY (SELECT 1) TO PROGRAM 'id';",
    ],
)
def test_roles_sql_rejects(sql: str) -> None:
    assert check_roles_sql(sql), sql


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE risk_limits (a int);",
        "CREATE TEMP TABLE config.x (a int);",
        "CREATE SCHEMA evil;",
        "CREATE SCHEMA market AUTHORIZATION kbot_ingest;",
        "GRANT CREATE ON SCHEMA market TO kbot_ingest;",
        "GRANT ALL ON SCHEMA market TO kbot_ingest;",
        "GRANT USAGE ON SCHEMA market TO PUBLIC;",
        "GRANT UPDATE ON TABLE config.risk_limits TO kbot_risk;",
        "GRANT DELETE ON TABLE config.risk_limits TO kbot_risk;",
        "GRANT SELECT ON TABLE config.risk_limits TO kbot_risk WITH GRANT OPTION;",
        "GRANT SELECT ON ALL TABLES IN SCHEMA config TO kbot_risk;",
        "GRANT USAGE ON SCHEMA config TO kbot_owner;",
        "INSERT INTO trading.signals VALUES (1);",
        "INSERT INTO config.risk_limits (version) SELECT 2;",
        "UPDATE config.risk_limits SET max_futures_leverage = 3;",
        "DELETE FROM config.risk_limits;",
        "DROP TABLE config.risk_limits;",
        "SET ROLE postgres;",
        "CREATE EXTENSION plpython3u;",
        "CREATE FUNCTION trading.f() RETURNS int LANGUAGE sql SECURITY DEFINER AS 'SELECT 1';",
        "ALTER TABLE config.risk_limits OWNER TO kbot_ingest;",
        "this is not SQL;",
    ],
)
def test_migration_sql_rejects(sql: str) -> None:
    assert check_migration_sql(sql, "test.sql"), sql


# --- grants outside the role matrix of §9 (reviewer finding 1) -------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # The reviewer's examples: §9 says kbot_ingest has nothing in trading.
        "GRANT USAGE ON SCHEMA trading TO kbot_ingest;",
        "GRANT INSERT ON TABLE trading.signals TO kbot_ingest;",
        # Approvals belong only to kbot_risk.
        "GRANT INSERT ON TABLE trading.approved_orders TO kbot_strategy;",
        "GRANT INSERT ON TABLE trading.risk_decisions TO kbot_broker;",
        # Nobody but kbot_owner writes the limits.
        "GRANT INSERT ON TABLE config.risk_limits TO kbot_web;",
        "GRANT INSERT ON TABLE config.risk_limits TO kbot_risk;",
        # Risk cannot execute; Telegram can only request a pause; backup never gets grants.
        "GRANT INSERT ON TABLE trading.paper_fills TO kbot_risk;",
        "GRANT INSERT ON TABLE trading.signals TO kbot_telegram;",
        "GRANT SELECT ON TABLE config.risk_limits TO kbot_backup;",
        # Compatible with §9 but not in the exact matrix yet: also rejected.
        "GRANT SELECT ON TABLE config.risk_limits TO kbot_web;",
        "GRANT USAGE ON SCHEMA market TO kbot_web;",
        "GRANT SELECT ON TABLE market.depth_metrics TO kbot_strategy;",
        "GRANT SELECT ON TABLE trading.signals TO kbot_strategy;",
        # §9 and F3-A10: kbot_strategy only inserts signals and intents (02 §12.6.3).
        "GRANT INSERT ON TABLE market.candles TO kbot_strategy;",
        "GRANT INSERT ON TABLE config.strategy_versions TO kbot_strategy;",
        # One allowed grant does not cover another in the same statement.
        "GRANT USAGE ON SCHEMA config TO kbot_risk, kbot_ingest;",
    ],
)
def test_grants_outside_the_role_matrix_are_rejected(sql: str) -> None:
    problems = check_migration_sql(sql, "test.sql")
    assert any("grant not allowed" in str(problem) for problem in problems), problems


def test_the_grants_of_the_matrix_are_accepted() -> None:
    sql = (
        "GRANT USAGE ON SCHEMA config TO kbot_risk, kbot_watchdog;"
        "GRANT SELECT ON TABLE config.risk_limits TO kbot_risk, kbot_watchdog;"
        "REVOKE ALL ON SCHEMA public FROM PUBLIC;"
    )
    assert check_migration_sql(sql, "test.sql") == []


# --- table definitions (reviewer finding 2) ---------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        # The reviewer's example: a CHECK with a side effect on every insert.
        "CREATE TABLE config.example (payload text, CHECK (pg_notify('canal', payload) IS NULL));",
        "CREATE TABLE config.x (a text CHECK (pg_notify('canal', a) IS NULL));",
        "CREATE TABLE config.x (a numeric CHECK (a > random()));",
        "CREATE TABLE config.x (a text CHECK (a = (SELECT 'x')));",
        "CREATE TABLE config.x (a text CHECK (a OPERATOR(public.=) 'x'));",
        "CREATE TABLE config.x (a bigint DEFAULT nextval('config.s'));",
        "CREATE TABLE config.x (a text DEFAULT set_config('search_path', 'public', false));",
        "CREATE TABLE config.x (a numeric DEFAULT pg_sleep(1));",
        "CREATE TABLE config.x (a numeric DEFAULT random());",
        "CREATE TABLE config.x (a text DEFAULT current_user);",
        "CREATE TABLE config.x (a timestamptz DEFAULT pg_catalog.clock_timestamp());",
        "CREATE TABLE config.x (a int GENERATED ALWAYS AS IDENTITY);",
        "CREATE TABLE config.x (a int, b int GENERATED ALWAYS AS (a * 2) STORED);",
        "CREATE TABLE market.feed_trades (kucoin_time text, adelantada boolean"
        " GENERATED ALWAYS AS (kucoin_time::numeric > 1) VIRTUAL);",
        "CREATE TABLE market.feed_trades (recibido timestamptz, adelantada boolean"
        " GENERATED ALWAYS AS (extract(hour FROM recibido) > 1) STORED);",
        "CREATE TABLE market.feed_trades (kucoin_time text, adelantada boolean"
        " GENERATED ALWAYS AS (random() > 0.5) STORED);",
        'CREATE TABLE config.x (a text COLLATE "C");',
        "CREATE TABLE config.x (a money);",
        "CREATE TABLE config.x (a public.evil_type);",
        "CREATE TABLE config.x (a text[]);",
        "CREATE TABLE config.x (LIKE config.risk_limits);",
        "CREATE TABLE config.x (a int) WITH (fillfactor = 70);",
        "CREATE TABLE config.x (a int) INHERITS (config.risk_limits);",
        "CREATE TABLE config.x (a int) PARTITION BY RANGE (a);",
        "CREATE TABLE IF NOT EXISTS config.x (a int);",
        "CREATE TABLE config.x (a int REFERENCES public.t (id));",
        "CREATE TABLE config.x (a int REFERENCES config.t (id) ON DELETE CASCADE);",
        "CREATE TABLE config.x (a int, EXCLUDE USING gist (a WITH =));",
        "CREATE TABLE config.x (a int PRIMARY KEY WITH (fillfactor = 70));",
    ],
)
def test_table_definitions_outside_the_whitelist_are_rejected(sql: str) -> None:
    assert check_migration_sql(sql, "test.sql"), sql


def test_an_ordinary_table_is_accepted() -> None:
    sql = """
        CREATE TABLE trading.example (
            id bigint PRIMARY KEY,
            parent_id bigint NOT NULL REFERENCES trading.parent (id),
            side text NOT NULL CHECK (side IN ('buy', 'sell')),
            qty numeric(38, 18) NOT NULL CHECK (qty > 0 AND qty <= 1000000),
            note text,
            settled boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (note IS NULL OR note <> ''),
            UNIQUE (parent_id, side)
        );
    """
    assert check_migration_sql(sql, "test.sql") == []


RISK_MIGRATION = "migrations/versions/0009_riesgo.sql"
RESOLVE = "ops.resolve_event(uuid, text)"
GIVEN = f"ALTER FUNCTION {RESOLVE} OWNER TO kbot_fn_owner;\n"
OWNER_EXECUTE = f"GRANT EXECUTE ON FUNCTION {RESOLVE} TO kbot_owner;\n"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        # The EXECUTE of kbot_owner before the change of owner goes to the new owner (F5E5A-01).
        (
            f"RESET ROLE;\n{GIVEN}{OWNER_EXECUTE}",
            f"{OWNER_EXECUTE}RESET ROLE;\n{GIVEN}",
            "right after its ALTER",
        ),
        (
            f"{GIVEN}{OWNER_EXECUTE}SET ROLE kbot_owner;\n",
            f"{GIVEN}SET ROLE kbot_owner;\n{OWNER_EXECUTE}",
            "right after its ALTER",
        ),
        # Of another function, or twice.
        (OWNER_EXECUTE, OWNER_EXECUTE.replace(RESOLVE, "ops.owner_halt(int8, bool, text)"), ""),
        (OWNER_EXECUTE, OWNER_EXECUTE * 2, "right after its ALTER"),
        # A private function, or the owner together with a service.
        (OWNER_EXECUTE, OWNER_EXECUTE.replace("resolve_event(uuid", "claim_events(text"), ""),
        (OWNER_EXECUTE, OWNER_EXECUTE.replace("kbot_owner", "kbot_owner, kbot_risk"), ""),
    ],
)
def test_the_owner_executes_only_its_procedure(
    repo_root: Path, old: str, new: str, message: str
) -> None:
    text = (repo_root / RISK_MIGRATION).read_text(encoding="utf-8")
    assert check_migration_sql(text, RISK_MIGRATION) == []
    assert text.count(old) == 1
    problems = check_migration_sql(text.replace(old, new), RISK_MIGRATION)
    assert any(message in str(problem) for problem in problems), problems


KRAKEN_MIGRATION = "migrations/versions/0011_kraken.sql"
ORIGEN = "ALTER TABLE market.funding_rates ADD COLUMN origen text;"
EVIDENCE = "ALTER TABLE market.candles DROP CONSTRAINT candles_evidence_check;"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        # A new column is one of the two, of its table, and empty in the rows that are.
        (ORIGEN, ORIGEN.replace("origen", "otra"), "not an added column"),
        (ORIGEN, ORIGEN.replace("funding_rates", "candles"), "not an added column"),
        (ORIGEN, ORIGEN.replace("COLUMN", "COLUMN IF NOT EXISTS"), "IF NOT EXISTS"),
        (ORIGEN, ORIGEN.replace("text;", "text NOT NULL;"), "only its name and type"),
        (ORIGEN, ORIGEN.replace("text;", "text DEFAULT 'vigente';"), "only its name and type"),
        (ORIGEN, ORIGEN.replace("text;", "xml;"), "xml"),
        (ORIGEN, "ALTER TABLE market.funding_rates DROP COLUMN kind;", "may only drop and add"),
        (ORIGEN, "ALTER TABLE market.funding_rates ALTER COLUMN kind DROP NOT NULL;", "may only"),
        # A CHECK is dropped only where a wider one is written, and those of the ledger are not
        # of this migration.
        (EVIDENCE, EVIDENCE.replace("evidence", "state"), "not a widened CHECK"),
        (
            EVIDENCE,
            "ALTER TABLE ledger.events DROP CONSTRAINT events_kind_check;",
            "not a widened CHECK",
        ),
        (
            "ADD CONSTRAINT funding_rates_origen_check",
            "ADD CONSTRAINT otra_check",
            "not a widened CHECK",
        ),
        ("origen IS NULL OR (", "length(origen) = 0 OR (", "length"),
        # The one row that is not a constant is exactly that one.
        ("ELSE 'kucoin' END", "ELSE 'kraken' END", "INSERT must be exactly"),
        ("SELECT\n    CASE", "SELECT pg_sleep(1),\n    CASE", "INSERT must be exactly"),
        ("INSERT INTO market.exchange", "INSERT INTO config.risk_limits", "must be exactly"),
        # Its triggers and its function.
        ("BEFORE INSERT ON trading.paper_accounts", "AFTER INSERT ON trading.paper_accounts", ""),
        ("IS DISTINCT FROM 'kucoin'", "= 'kraken'", "not the approved one"),
        (
            "GRANT SELECT ON TABLE market.exchange\n",
            "GRANT SELECT, INSERT ON TABLE market.exchange\n",
            "grant not allowed",
        ),
        ("kbot_retire, kbot_upload, kbot_fn_owner;", "kbot_news;", "grant not allowed"),
    ],
)
def test_the_migration_of_kraken_does_only_what_it_says(
    repo_root: Path, old: str, new: str, message: str
) -> None:
    text = (repo_root / KRAKEN_MIGRATION).read_text(encoding="utf-8")
    assert check_migration_sql(text, KRAKEN_MIGRATION) == []
    assert text.count(old) == 1, old
    problems = check_migration_sql(text.replace(old, new), KRAKEN_MIGRATION)
    assert any(message in str(problem) for problem in problems), problems


SIM_MIGRATION = "migrations/versions/0012_kraken_simulado.sql"
RELEASE = "CREATE OR REPLACE FUNCTION trading.release_reservation("
DROP_KR14 = "DROP FUNCTION trading.reject_foreign_account();"


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (RELEASE, RELEASE.replace(" OR REPLACE", ""), "CREATE OR REPLACE and procedures"),
        (RELEASE, RELEASE.replace("release_reservation", "consume"), "function not allowed"),
        (
            "CREATE FUNCTION ledger.check_currency()",
            "CREATE OR REPLACE FUNCTION ledger.check_currency()",
            "CREATE OR REPLACE and procedures",
        ),
        ("'unit', v_unit, 'amount', v_amount", "'unit', 'USD', 'amount', v_amount", "its body"),
        (f"RESET ROLE;\n{DROP_KR14}\nSET ROLE kbot_owner;", DROP_KR14, "between RESET ROLE"),
        (DROP_KR14, f"{DROP_KR14}\nSELECT 1;", "statement not in the whitelist"),
        (DROP_KR14, "DROP FUNCTION trading.write_step();", "DROP FUNCTION not allowed here"),
        (
            "DROP TRIGGER paper_accounts_de_su_exchange ON trading.paper_accounts;",
            "DROP TRIGGER paper_accounts_solo_insercion ON trading.paper_accounts;",
            "DROP TRIGGER not allowed here",
        ),
        (
            "DROP TRIGGER paper_accounts_de_su_exchange ON trading.paper_accounts;",
            "DROP TRIGGER IF EXISTS paper_accounts_de_su_exchange ON trading.paper_accounts;",
            "without IF EXISTS",
        ),
        ("DROP CONSTRAINT accounts_check;", "DROP CONSTRAINT accounts_key;", "not a widened CHECK"),
        (
            "REVOKE ALL ON FUNCTION trading.check_target_candle() FROM PUBLIC;",
            "",
            "REVOKE ALL FROM PUBLIC missing",
        ),
    ],
)
def test_the_simulated_of_kraken_replaces_only_what_it_says(
    repo_root: Path, old: str, new: str, message: str
) -> None:
    text = (repo_root / SIM_MIGRATION).read_text(encoding="utf-8")
    assert check_migration_sql(text, SIM_MIGRATION) == []
    assert text.count(old) == 1, old
    problems = check_migration_sql(text.replace(old, new), SIM_MIGRATION)
    assert any(message in str(problem) for problem in problems), problems


def test_a_replaced_function_keeps_its_first_body_in_its_first_migration(repo_root: Path) -> None:
    """The approved body of each migration is its own: neither takes that of the other."""
    first = (repo_root / "migrations/versions/0009_riesgo.sql").read_text(encoding="utf-8")
    later = (repo_root / SIM_MIGRATION).read_text(encoding="utf-8")
    assert check_migration_sql(first, "migrations/versions/0009_riesgo.sql") == []
    swapped = first.replace("'unit', 'USDT'", "'unit', v_unit")
    assert any("its body" in str(p) for p in check_migration_sql(swapped, SIM_MIGRATION))
    rejected = [str(p) for p in check_migration_sql(later, "migrations/versions/0013_otra.sql")]
    assert any("release_reservation" in p and "CREATE OR REPLACE" in p for p in rejected)


def test_no_other_migration_adds_a_column_or_writes_that_row(repo_root: Path) -> None:
    text = (repo_root / KRAKEN_MIGRATION).read_text(encoding="utf-8")
    rejected = [str(p) for p in check_migration_sql(text, "migrations/versions/0012_otra.sql")]
    assert sum("AlterTableStmt" in p for p in rejected) == 8
    assert any("INSERT not allowed into market.exchange" in p for p in rejected)


@pytest.mark.parametrize(
    "module",
    [
        "from alembic import op\n\ndef upgrade():\n    op.execute('DROP SCHEMA config')\n",
        "import os\n",
        "from kbot.db.sqlfile import execute_sql_file as run\n",
        "from sqlalchemy import text\n",
    ],
)
def test_migration_modules_cannot_run_their_own_sql(module: str) -> None:
    assert check_migration_module(module, "test.py"), module


@pytest.fixture(scope="module")
def valid_module(repo_root: Path) -> str:
    # The first migration, by name: the order of glob() depends on the file system, and with
    # 0004 the CI runner sometimes listed another one first.
    module = sorted((repo_root / "migrations" / "versions").glob("*.py"))[0]
    return module.read_text(encoding="utf-8")


def test_a_valid_migration_module_passes(valid_module: str) -> None:
    assert check_migration_module(valid_module, "valid.py") == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # SQL outside migrations/versions would never be analyzed.
        ('Path(__file__).with_suffix(".sql")', 'Path("sql/roles.sql")'),
        ('Path(__file__).with_suffix(".sql")', 'Path(__file__).parent / "other.sql"'),
        ('Path(__file__).with_suffix(".sql")', 'Path(__file__).with_suffix(".txt")'),
        ("def upgrade() -> None:\n", "def upgrade() -> None:\n    print('extra')\n"),
        ("def downgrade() -> None:\n", "@staticmethod\ndef downgrade() -> None:\n"),
        ("raise NotImplementedError(", "raise RuntimeError("),
        ('revision = "0001"', 'revision = open("rev").read()'),
        ("def downgrade", "def upgrade_extra():\n    pass\n\n\ndef downgrade"),
    ],
)
def test_tampered_migration_modules_are_rejected(valid_module: str, old: str, new: str) -> None:
    assert old in valid_module
    tampered = valid_module.replace(old, new, 1)
    assert check_migration_module(tampered, "tampered.py"), new


def test_extra_module_level_code_is_rejected(valid_module: str) -> None:
    assert check_migration_module(valid_module + "\nprint('side effect')\n", "extra.py")


# --- partitioning and SECURITY DEFINER functions (02 §3.9) ---------------------------------

REBUILD = "migrations/versions/0003_particiones.sql"
DEFINER = (
    "CREATE FUNCTION market.seal_day(p_day date) RETURNS int4 LANGUAGE plpgsql"
    " SECURITY DEFINER SET search_path = market, pg_temp SET TimeZone = 'UTC'"
    " SET lock_timeout = '5s' AS $$ DECLARE n int8; BEGIN {body} RETURN 1; END $$;"
)
REVOKE = "REVOKE ALL ON FUNCTION market.seal_day(date) FROM PUBLIC;"


def definer(body: str = "") -> str:
    return DEFINER.format(body=body) + REVOKE


def test_a_definer_body_that_was_not_approved_is_rejected() -> None:
    """Closed validation (review of E3a, E3a-01): even a harmless body is rejected unless
    it is one of the bodies approved in sql/security_definer_catalog.json."""
    problems = [str(p) for p in check_migration_sql(definer(), "test.sql")]
    assert any("not the approved one" in problem for problem in problems), problems


def test_one_change_in_an_approved_body_is_rejected(repo_root: Path) -> None:
    text = (repo_root / REBUILD).read_text(encoding="utf-8")
    assert check_migration_sql(text, REBUILD) == []
    changed = text.replace("RETURN v_created;", "RETURN v_created + 0;")
    assert changed != text
    problems = [str(p) for p in check_migration_sql(changed, REBUILD)]
    assert any("prepare_partitions(): its body is not" in p for p in problems), problems


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            "WITH gone AS (DELETE FROM config.risk_limits RETURNING 1)"
            " SELECT count(*) INTO n FROM gone;",
            "WITH may not modify",
        ),
        ("PERFORM pg_catalog.pg_terminate_backend(1);", "PERFORM may only take"),
        ("EXECUTE format('TRUNCATE market.%I', 'x');", "template not approved"),
        ("UPDATE market.archive_seals SET day = p_day;", "not allowed in a SECURITY DEFINER"),
    ],
)
def test_the_body_checks_hold_also_without_the_closed_list(body: str, message: str) -> None:
    problems = [str(p) for p in check_migration_sql(definer(body), "test.sql")]
    assert any(message in problem for problem in problems), problems


def test_revoking_only_the_grant_option_does_not_count() -> None:
    sql = DEFINER.format(body="") + (
        "REVOKE GRANT OPTION FOR ALL ON FUNCTION market.seal_day(date) FROM PUBLIC;"
    )
    problems = [str(p) for p in check_migration_sql(sql, "test.sql")]
    assert any("REVOKE ALL FROM PUBLIC missing" in p for p in problems), problems


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE market.instruments (a timestamptz NOT NULL) PARTITION BY RANGE (a);",
        "CREATE TABLE market.candles (open_time timestamptz) PARTITION BY LIST (open_time);",
        "CREATE TABLE market.candles (open_time text NOT NULL) PARTITION BY RANGE (open_time);",
        "CREATE TABLE market.candles_p1 PARTITION OF market.candles"
        " FOR VALUES FROM ('2026-11-10') TO ('2026-11-11');",
        "LOCK TABLE market.candles IN ACCESS EXCLUSIVE MODE;",
        "SET LOCAL lock_timeout = '5s';",
        "ALTER TABLE market.candles ADD CONSTRAINT x CHECK (false);",
        "DROP TABLE market.candles;",
        "CREATE TABLE market.x (a timestamptz, CHECK (date_trunc(a::text, a) = a));",
        "CREATE TABLE market.x (a timestamptz, CHECK (now() > a));",
        definer().replace("market.seal_day(p_day date)", "market.other(p_day date)"),
        definer().replace("SECURITY DEFINER", ""),
        definer().replace("SET lock_timeout = '5s'", ""),
        definer().replace("search_path = market, pg_temp", "search_path = pg_temp, market"),
        definer().replace("LANGUAGE plpgsql", "LANGUAGE sql"),
        definer().replace(REVOKE, ""),
        definer("EXECUTE 'DROP TABLE market.candles';"),
        definer("EXECUTE format('DROP TABLE market.%I CASCADE', 'x');"),
        definer("EXECUTE format('TRUNCATE market.%I', 'x');"),
        definer("UPDATE market.archive_seals SET day = p_day;"),
        definer("DELETE FROM market.candles;"),
        definer("INSERT INTO market.candles (series) VALUES ('last');"),
        definer(
            "WITH gone AS (DELETE FROM config.risk_limits RETURNING 1)"
            " SELECT count(*) INTO n FROM gone;"
        ),
        definer("EXECUTE format('DROP TABLE market.%I', 'instruments');"),
        definer("PERFORM pg_catalog.pg_terminate_backend(1);"),
        "GRANT EXECUTE ON FUNCTION market.seal_day(date) TO PUBLIC;",
        "GRANT EXECUTE ON FUNCTION market.retire_day(date) TO kbot_archive;",
        "GRANT EXECUTE ON FUNCTION market.seal_day(date) TO kbot_ingest;",
        "GRANT EXECUTE ON FUNCTION market.other(date) TO kbot_archive;",
    ],
)
def test_partitions_and_definer_functions_outside_the_design_are_rejected(sql: str) -> None:
    assert check_migration_sql(sql, "test.sql"), sql


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE market.candles CASCADE;",
        "DROP TABLE IF EXISTS market.candles;",
        "DROP TABLE market.instruments;",
        "LOCK TABLE market.candles IN SHARE MODE;",
        "LOCK TABLE market.instruments IN ACCESS EXCLUSIVE MODE;",
        "SET LOCAL statement_timeout = 0;",
        "SET lock_timeout = '5s';",
        "ALTER TABLE market.candles ADD CONSTRAINT x CHECK (false) NOT VALID;",
        "ALTER TABLE market.candles ADD CONSTRAINT x CHECK (true);",
        "ALTER TABLE market.instruments ADD CONSTRAINT x CHECK (false);",
        "ALTER TABLE market.candles DROP CONSTRAINT x;",
    ],
)
def test_the_rebuild_migration_only_locks_checks_and_drops_the_twelve(sql: str) -> None:
    assert check_migration_sql(sql, REBUILD), sql


def test_the_rebuild_statements_are_accepted_in_the_rebuild_migration() -> None:
    sql = (
        "SET LOCAL lock_timeout = '5s';"
        " LOCK TABLE market.candles IN ACCESS EXCLUSIVE MODE;"
        " ALTER TABLE market.candles ADD CONSTRAINT candles_vacia CHECK (false);"
        " DROP TABLE market.candles;"
    )
    assert check_migration_sql(sql, REBUILD) == []


TURN = "ALTER TABLE trading.intents ADD COLUMN turn int8 DEFAULT trading.this_turn();"


@pytest.mark.parametrize(
    "sql",
    [
        TURN.replace("trading.intents", "trading.signals"),  # of no account
        TURN.replace("trading.intents", "market.feed_trades"),
        TURN.replace("turn int8", "turno int8"),
        TURN.replace("int8", "text"),
        TURN.replace("trading.this_turn()", "trading.lock_account(1, 'riesgo')"),
        TURN.replace("trading.this_turn()", "pg_current_xact_id()"),
        TURN.replace(";", ", DROP COLUMN request;"),
        "ALTER TABLE trading.intents DROP COLUMN turn;",
        "ALTER TABLE trading.intents ALTER COLUMN turn SET DEFAULT 1;",
        "ALTER TABLE market.feed_holds DROP CONSTRAINT feed_holds_pkey;",
        "ALTER TABLE market.feed_batches DROP CONSTRAINT feed_batches_check;",
    ],
)
def test_the_migration_of_the_simulated_account_only_adds_its_turns(sql: str) -> None:
    given = _without_what_is_missing(sql)
    assert given, sql


def _without_what_is_missing(sql: str) -> list[str]:
    """What the guard says of a piece of 0012, without what only the rest of it would give."""
    said = [str(p) for p in check_migration_sql(sql, grant_policy.SIMULADO)]
    return [p for p in said if "is not given to" not in p and "is not created" not in p]


def test_the_columns_of_the_turns() -> None:
    assert _without_what_is_missing(TURN) == []
    assert check_migration_sql(TURN, "test.sql"), "another migration adds it"


def _view(repo_root: Path) -> str:
    text = (repo_root / grant_policy.SIMULADO).read_text(encoding="utf-8")
    begin = text.index("CREATE VIEW trading.trade_journal")
    return text[begin : text.index(";", begin) + 1]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("trading.trade_journal", "trading.trades"),
        ("trading.trade_journal", "trading.trade_journal WITH (security_invoker = true)"),
        ("CREATE VIEW", "CREATE OR REPLACE VIEW"),
        ("-booked.total AS total", "booked.total AS total"),
        ("i.kind = 'entrada'", "true"),
        ("i.deadline,", "trading.next_turn() AS deadline,"),
    ],
)
def test_a_view_is_the_approved_one_to_the_letter(repo_root: Path, old: str, new: str) -> None:
    view = _view(repo_root)
    assert _without_what_is_missing(view) == []
    assert view.count(old) >= 1
    assert _without_what_is_missing(view.replace(old, new, 1)), f"{old} -> {new}"


def test_a_view_is_created_once_and_in_its_migration(repo_root: Path) -> None:
    view = _view(repo_root)
    assert _without_what_is_missing(view + "\n" + view), "created twice"
    assert check_migration_sql(view, "test.sql"), "another migration creates it"
    said = [str(p) for p in check_migration_sql(TURN, grant_policy.SIMULADO)]
    assert any("trading.trade_journal is not created" in p for p in said), said
    materialized = view.replace("CREATE VIEW", "CREATE MATERIALIZED VIEW")
    assert _without_what_is_missing(materialized), "a materialized one"


@pytest.mark.parametrize(
    ("where", "accepted"),
    [
        ("kind IN ('abierta', 'imposible')", True),
        ("kind IN ('abierta')", False),
        ("kind IN ('abierta', 'imposible', 'cerrada')", False),
        ("kind = 'abierta'", False),
        (None, False),
    ],
)
def test_the_one_answer_index_of_the_feed_is_exactly_its_condition(
    where: str | None, accepted: bool
) -> None:
    from tools.sql_guard import FEED_INDEXES, _create_index

    sql = "CREATE UNIQUE INDEX feed_coverage_una_respuesta ON market.feed_coverage (interest_id)"
    stmt = pglast.parse_sql(sql + (f" WHERE {where}" if where else ""))[0].stmt
    assert (_create_index(stmt, FEED_INDEXES) == []) is accepted


LATE = (
    "kucoin_time::numeric"
    " < (extract(epoch FROM recibido - timestamptz '1970-01-01 00:00:00+00') - 300) * 1000000000"
)


@pytest.mark.parametrize(
    ("sql", "accepted"),
    [
        ("INDEX feed_trades_recibido ON market.feed_trades (market, symbol, recibido)", True),
        ("INDEX feed_marks_recibido ON market.feed_marks (symbol, recibido)", True),
        ("INDEX feed_marks_recibido ON market.feed_marks (recibido, symbol)", False),
        ("INDEX feed_marks_recibido ON market.feed_marks (symbol, recibido DESC)", False),
        ("UNIQUE INDEX feed_marks_recibido ON market.feed_marks (symbol, recibido)", False),
        ("INDEX feed_marks_otro ON market.feed_marks (symbol, recibido)", False),
        ("INDEX feed_marks_recibido ON trading.feed_marks (symbol, recibido)", False),
        (
            "INDEX feed_marks_progreso"
            " ON market.feed_marks (symbol, (kucoin_time::numeric), recibido)",
            True,
        ),
        ("INDEX feed_marks_progreso ON market.feed_marks (symbol, kucoin_time, recibido)", False),
        (
            "INDEX feed_marks_progreso"
            " ON market.feed_marks (symbol, (kucoin_time::int8), recibido)",
            False,
        ),
        (
            "INDEX feed_marks_progreso"
            " ON market.feed_marks (symbol, (kucoin_time::numeric) DESC, recibido)",
            False,
        ),
        (
            "INDEX feed_marks_recibido ON market.feed_marks (symbol, (kucoin_time::numeric))",
            False,
        ),
        (f"INDEX feed_trades_atrasadas ON market.feed_trades (market, symbol) WHERE {LATE}", True),
        ("INDEX feed_trades_atrasadas ON market.feed_trades (market, symbol)", False),
        (
            "INDEX feed_trades_atrasadas ON market.feed_trades (market, symbol)"
            f" WHERE {LATE.replace('300', '30')}",
            False,
        ),
        (f"INDEX feed_trades_atrasadas ON market.feed_trades (symbol) WHERE {LATE}", False),
        ("INDEX feed_coverage_par ON market.feed_coverage (market, symbol)", True),
        ("INDEX feed_coverage_par ON market.feed_coverage (symbol)", False),
        (
            "INDEX feed_batches_perdidos ON market.feed_batches (lost_to)"
            " WHERE lost_from IS NOT NULL",
            True,
        ),
        ("INDEX feed_batches_perdidos ON market.feed_batches (lost_to)", False),
        (
            "INDEX feed_batches_perdidos ON market.feed_batches (lost_to)"
            " WHERE lost_to IS NOT NULL",
            False,
        ),
        # the ones of 0008 stay in 0008
        ("INDEX feed_marks_lote ON market.feed_marks (batch_id)", False),
    ],
)
def test_the_risk_migration_only_adds_the_indexes_of_what_the_layer_reads(
    sql: str, accepted: bool
) -> None:
    from tools.sql_guard import RISK_INDEXES, _create_index

    stmt = pglast.parse_sql(f"CREATE {sql};")[0].stmt
    assert (_create_index(stmt, RISK_INDEXES) == []) is accepted


@pytest.mark.parametrize(
    ("table", "key", "accepted"),
    [
        ("component_events", "FOREIGN KEY (a) REFERENCES trading.lots (a)", True),
        ("component_events", "FOREIGN KEY (a) REFERENCES trading.funding_bookings (a)", True),
        # the rest of what a component is made of is checked at once
        ("component_events", "FOREIGN KEY (a) REFERENCES trading.components (a)", False),
        ("component_events", "FOREIGN KEY (a) REFERENCES market.lots (a)", False),
        ("component_events", "UNIQUE (a)", False),
        ("component_events", "PRIMARY KEY (a)", False),
        ("lots", "FOREIGN KEY (a) REFERENCES trading.funding_bookings (a)", False),
    ],
)
def test_only_the_keys_of_a_component_wait_for_the_commit(
    table: str, key: str, accepted: bool
) -> None:
    # F5E5A-13: of a table of the layer, nothing else may be missing until the commit
    sql = f"CREATE TABLE trading.{table} (a int, {key}{{}});"
    assert check_migration_sql(sql.format(""), "test.sql") == []
    problems = check_migration_sql(sql.format(" DEFERRABLE INITIALLY DEFERRED"), "test.sql")
    assert (problems == []) is accepted, problems
    # one that only waits when somebody asks for it is not one of them
    assert check_migration_sql(sql.format(" DEFERRABLE"), "test.sql")


def test_the_indexes_of_the_snapshot_are_only_of_the_risk_migration() -> None:
    sql = "CREATE INDEX feed_marks_recibido ON market.feed_marks (symbol, recibido);"
    for other in ("migrations/versions/0008_alimento.sql", "migrations/versions/0010_x.sql"):
        assert check_migration_sql(sql, other)
