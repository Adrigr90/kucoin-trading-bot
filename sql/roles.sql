-- Cluster-wide objects only (spec 02 §9, roles and credentials).
-- Applied once by the PostgreSQL administrator as postgres, over the Unix socket with peer.
-- No role has a password: with PASSWORD NULL, password authentication always fails.
-- Object privileges and functions belong in the migrations, not here.

-- Owners: they never log in.
CREATE ROLE kbot_owner NOLOGIN PASSWORD NULL;
CREATE ROLE kbot_fn_owner NOLOGIN PASSWORD NULL;

-- Service roles: one per process (02 §1.1), peer login from their own system user.
CREATE ROLE kbot_ingest LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_news LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_strategy LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_risk LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_broker LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_watchdog LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_web LOGIN PASSWORD NULL CONNECTION LIMIT 5;
CREATE ROLE kbot_telegram LOGIN PASSWORD NULL CONNECTION LIMIT 5;

-- Backups: read-only.
CREATE ROLE kbot_backup LOGIN PASSWORD NULL CONNECTION LIMIT 2;
GRANT pg_read_all_data TO kbot_backup;

-- Historical archive (phase 2, stage E3, 02 §3.9): reads market, writes the archive
-- tables and calls only the partition functions it is granted. It owns nothing.
CREATE ROLE kbot_archive LOGIN PASSWORD NULL CONNECTION LIMIT 2;

-- Retirement of the days (phase 2, stage E4c-4b, 02 §13.1, point 4): reads the archive and
-- retires only through its function. The upload service: only the four functions of the
-- deletions of the bucket.
CREATE ROLE kbot_retire LOGIN PASSWORD NULL CONNECTION LIMIT 2;
CREATE ROLE kbot_upload LOGIN PASSWORD NULL CONNECTION LIMIT 2;

-- Provisional values, to be adjusted with the consumption measured in phase 2.
ALTER ROLE kbot_ingest SET statement_timeout = '30s';
ALTER ROLE kbot_news SET statement_timeout = '30s';
ALTER ROLE kbot_strategy SET statement_timeout = '30s';
ALTER ROLE kbot_risk SET statement_timeout = '30s';
ALTER ROLE kbot_broker SET statement_timeout = '30s';
ALTER ROLE kbot_watchdog SET statement_timeout = '30s';
ALTER ROLE kbot_web SET statement_timeout = '30s';
ALTER ROLE kbot_telegram SET statement_timeout = '30s';
ALTER ROLE kbot_backup SET statement_timeout = 0;
ALTER ROLE kbot_archive SET statement_timeout = '1h';
ALTER ROLE kbot_retire SET statement_timeout = '1h';
ALTER ROLE kbot_upload SET statement_timeout = '30s';

-- The processes that take the account (02 §7.7.2): one that hangs with it lets it go, whatever
-- its statements last. The longest step of the broker is some 24 s (§7.5.19).
ALTER ROLE kbot_risk SET transaction_timeout = '20s';
ALTER ROLE kbot_watchdog SET transaction_timeout = '20s';
ALTER ROLE kbot_broker SET transaction_timeout = '90s';

-- The project database. PUBLIC loses its default CONNECT and TEMPORARY rights, so no
-- service can create objects even in a temporary schema.
CREATE DATABASE kbot OWNER kbot_owner;
REVOKE ALL ON DATABASE kbot FROM PUBLIC;
GRANT CONNECT ON DATABASE kbot TO
    kbot_ingest, kbot_news, kbot_strategy, kbot_risk, kbot_broker,
    kbot_watchdog, kbot_web, kbot_telegram, kbot_backup, kbot_archive,
    kbot_retire, kbot_upload;
