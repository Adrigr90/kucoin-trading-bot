"""Names of the database, schemas and roles (spec 02 §1.1, §1.3 and §9)."""

from __future__ import annotations

from collections.abc import Sequence

from kbot.core import instancia

DATABASE = instancia.INSTANCE.database
SOCKET_DIR = instancia.SOCKET_DIR

CREATE_DATABASE = "CREATE DATABASE kbot "

SCHEMAS = frozenset({"market", "trading", "ledger", "news", "ai", "ops", "config"})

OWNER = "kbot_owner"
FUNCTION_OWNER = "kbot_fn_owner"
BACKUP = "kbot_backup"

SERVICE_ROLES: tuple[str, ...] = (
    "kbot_ingest",
    "kbot_news",
    "kbot_strategy",
    "kbot_risk",
    "kbot_broker",
    "kbot_watchdog",
    "kbot_web",
    "kbot_telegram",
)

# Phase 2, stage E3 (02 §3.9): prepares and seals the daily partitions through two
# SECURITY DEFINER functions, and archives the sealed days to Parquet.
ARCHIVE = "kbot_archive"

# Phase 2, stage E4c-4b (02 §13.1, point 4): retires the days older than 90 days through its
# one function, after checking the proof, the Parquet and the fingerprints by itself.
RETIRE = "kbot_retire"
# Phase 2, stage E4c-4b: the upload service authorizes and ends the deletions of the day
# copies of the bucket through four functions, and reads no table.
UPLOAD = "kbot_upload"

OWNER_ROLES: tuple[str, ...] = (OWNER, FUNCTION_OWNER)
LOGIN_ROLES: tuple[str, ...] = (*SERVICE_ROLES, BACKUP, ARCHIVE, RETIRE, UPLOAD)
PROJECT_ROLES: tuple[str, ...] = (*OWNER_ROLES, *LOGIN_ROLES)

# Who may connect to the database of each installation (02 §7.11.3, KI5): Kraken's has no news and
# nobody who looks at it from outside. Those of its simulated, since F5-K2 (§7.12.7).
SIMULATED: tuple[str, ...] = ("kbot_strategy", "kbot_risk", "kbot_broker", "kbot_watchdog")
KRAKEN_ROLES: tuple[str, ...] = ("kbot_ingest", BACKUP, ARCHIVE, RETIRE, UPLOAD, *SIMULATED)


def connect_roles(
    login_roles: Sequence[str] = LOGIN_ROLES, instance: instancia.Instance = instancia.INSTANCE
) -> tuple[str, ...]:
    """Of the login roles of a head, those with CONNECT to the database of the installation."""
    if instance.name == instancia.KUCOIN:
        return tuple(login_roles)
    return tuple(role for role in login_roles if role in KRAKEN_ROLES)


def database_of(roles_sql: str, instance: instancia.Instance = instancia.INSTANCE) -> str:
    """``roles.sql``, which creates KuCoin's database, for the one of this installation: the
    same roles, and its database with its CONNECT. KuCoin's comes out as it is."""
    start = roles_sql.find(CREATE_DATABASE)
    if start < 0:
        raise ValueError("roles.sql does not create the database kbot")
    if instance.name == instancia.KUCOIN:
        return roles_sql
    name = instance.database
    return (
        f"{roles_sql[:start]}CREATE DATABASE {name} OWNER {OWNER};\n"
        f"REVOKE ALL ON DATABASE {name} FROM PUBLIC;\n"
        f"GRANT CONNECT ON DATABASE {name} TO {', '.join(connect_roles(instance=instance))};\n"
    )
