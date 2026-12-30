"""Effective privileges, role memberships, ownership and default privileges (spec 02 §9).

The matrices use PostgreSQL's own has_table_privilege and has_schema_privilege, which
include privileges inherited through role membership and those of predefined roles such
as pg_read_all_data. Anything granted indirectly therefore shows up here as well.

The expected privileges are exactly the role matrix of tools/grant_policy.py plus the
read-only access of kbot_backup through pg_read_all_data: the live database may have
neither more nor fewer.
"""

from __future__ import annotations

import psycopg
import pytest

from kbot.db.roles import BACKUP, DATABASE, FUNCTION_OWNER, LOGIN_ROLES, OWNER, SCHEMAS
from kbot.ops import privileges
from tools.grant_policy import (
    ALLOWED_GRANTS,
    EVENT_LOCK_COLUMN,
    LOCK_COLUMN,
    PROCESS_UPDATED,
    TURN_UPDATED,
)
from tools.grant_policy import SCHEMA as SCHEMA_KIND
from tools.grant_policy import TABLE as TABLE_KIND

pytestmark = pytest.mark.db

TABLE_PRIVILEGES = [
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "TRUNCATE",
    "REFERENCES",
    "TRIGGER",
    "MAINTAIN",
]
SCHEMA_PRIVILEGES = ["USAGE", "CREATE"]
CHECKED_SCHEMAS = sorted(SCHEMAS | {"public"})
MATRIX_TABLE_PRIVILEGES = {
    (grant.role, grant.target, grant.privilege.upper())
    for grant in ALLOWED_GRANTS
    if grant.kind == TABLE_KIND
}
MATRIX_SCHEMA_PRIVILEGES = {
    (grant.role, grant.target, grant.privilege.upper())
    for grant in ALLOWED_GRANTS
    if grant.kind == SCHEMA_KIND
}
# Every role that must not own anything, plus the PUBLIC pseudo-role.
NON_OWNERS = [*LOGIN_ROLES, FUNCTION_OWNER, "public"]

RELATIONS_SQL = """
    SELECT c.oid::regclass::text
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
"""


def test_the_only_membership_is_backup_in_pg_read_all_data(admin: psycopg.Connection) -> None:
    rows = admin.execute(
        """
        SELECT r.rolname, m.rolname, m.rolsuper
        FROM pg_auth_members a
        JOIN pg_roles r ON r.oid = a.roleid
        JOIN pg_roles m ON m.oid = a.member
        WHERE r.rolname LIKE 'kbot\\_%' OR m.rolname LIKE 'kbot\\_%'
        """
    ).fetchall()
    unexpected = [
        (role, member)
        for role, member, member_is_superuser in rows
        if (role, member) != ("pg_read_all_data", BACKUP) and not member_is_superuser
    ]
    assert unexpected == []
    assert ("pg_read_all_data", BACKUP, False) in rows


def test_effective_table_privileges(admin: psycopg.Connection) -> None:
    granted = admin.execute(
        """
        SELECT who.name, c.oid::regclass::text, p.privilege
        FROM unnest(%s::text[]) AS who(name)
        CROSS JOIN pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        CROSS JOIN unnest(%s::text[]) AS p(privilege)
        WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND has_table_privilege(who.name, c.oid, p.privilege)
        """,
        (NON_OWNERS, TABLE_PRIVILEGES, CHECKED_SCHEMAS),
    ).fetchall()
    relations = [name for (name,) in admin.execute(RELATIONS_SQL, (CHECKED_SCHEMAS,))]
    assert "config.risk_limits" in relations

    expected = {(BACKUP, relation, "SELECT") for relation in relations}
    expected |= MATRIX_TABLE_PRIVILEGES
    assert set(granted) == expected


def test_effective_column_privileges(admin: psycopg.Connection) -> None:
    """F5-E1b (02 §5.8.6): the only privileges on a column without its table are the UPDATE that
    kbot_fn_owner needs for SELECT ... FOR UPDATE and those of the rows updated in place."""
    granted = admin.execute(
        """
        SELECT who.name, c.oid::regclass::text || '.' || a.attname, p.privilege
        FROM unnest(%s::text[]) AS who(name)
        CROSS JOIN pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
        CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS p(privilege)
        WHERE n.nspname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND has_column_privilege(who.name, c.oid, a.attnum, p.privilege)
          AND NOT has_table_privilege(who.name, c.oid, p.privilege)
        """,
        (NON_OWNERS, CHECKED_SCHEMAS),
    ).fetchall()
    assert set(granted) == {
        (FUNCTION_OWNER, LOCK_COLUMN, "UPDATE"),
        (FUNCTION_OWNER, EVENT_LOCK_COLUMN, "UPDATE"),
        # F5-E6a (02 §7.7): the last beat of a service and the last step of a life; and F5-E7a
        # (§7.8.6), the last turn of an account
        *(
            (FUNCTION_OWNER, f"{table}.{column}", "UPDATE")
            for table, columns in (PROCESS_UPDATED | TURN_UPDATED).items()
            for column in columns
        ),
    }
    assert privileges.column_problems(admin, []) != []
    assert (
        privileges.column_problems(
            admin, [(g.role, g.privilege, g.kind, g.target) for g in ALLOWED_GRANTS]
        )
        == []
    )


def test_effective_schema_privileges(admin: psycopg.Connection) -> None:
    granted = admin.execute(
        """
        SELECT who.name, s.name, p.privilege
        FROM unnest(%s::text[]) AS who(name)
        CROSS JOIN unnest(%s::text[]) AS s(name)
        CROSS JOIN unnest(%s::text[]) AS p(privilege)
        WHERE has_schema_privilege(who.name, s.name, p.privilege)
        """,
        (NON_OWNERS, CHECKED_SCHEMAS, SCHEMA_PRIVILEGES),
    ).fetchall()
    expected = {(BACKUP, schema, "USAGE") for schema in CHECKED_SCHEMAS}
    expected |= MATRIX_SCHEMA_PRIVILEGES
    assert set(granted) == expected


def test_project_objects_belong_to_kbot_owner(admin: psycopg.Connection) -> None:
    database_owner = admin.execute(
        "SELECT pg_get_userbyid(datdba)::text FROM pg_database WHERE datname = %s", (DATABASE,)
    ).fetchone()
    assert database_owner == (OWNER,)

    schema_owners = dict(
        admin.execute(
            "SELECT nspname::text, pg_get_userbyid(nspowner)::text FROM pg_namespace"
            " WHERE nspname = ANY(%s)",
            (sorted(SCHEMAS),),
        ).fetchall()
    )
    assert schema_owners == dict.fromkeys(SCHEMAS, OWNER)

    public_owner = admin.execute(
        "SELECT pg_get_userbyid(nspowner)::text FROM pg_namespace WHERE nspname = 'public'"
    ).fetchone()
    assert public_owner == ("pg_database_owner",)

    object_owners = admin.execute(
        """
        SELECT c.oid::regclass::text, pg_get_userbyid(c.relowner)::text
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = ANY(%s)
        """,
        (CHECKED_SCHEMAS,),
    ).fetchall()
    assert object_owners, "no objects found"
    assert {owner for _name, owner in object_owners} == {OWNER}, object_owners


def test_no_default_privileges_are_defined(admin: psycopg.Connection) -> None:
    assert admin.execute("SELECT count(*) FROM pg_default_acl").fetchone() == (0,)
