"""The expectations of a restore, by the head of migrations of its hot copy (E4C4-31).

A hot copy is checked against the roles, the role matrix and the catalog of the definer
functions of its own head, never against those of the installed code when they differ: a
copy taken before an update keeps the roles and the functions it had. The current head takes
them from the repository; an older head from its snapshot under ``sql/historico/<head>/``,
taken from Git at the commit where that head was the last one. Any other head is refused:
a copy is never checked against expectations nobody wrote down.

The copy of the global objects that comes with a hot copy may be newer than its head, so in
the isolated cluster the roles may be those of the installed code
(``pgcheck.EXPECTED_ATTRIBUTES``): a role created after the head may exist, without login to
the database and without any privilege on it, and one that the head had may have its new
attributes, such as the limit of its transactions (0010). Nothing else is relaxed.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kbot.db.roles import LOGIN_ROLES
from kbot.ops import pgcheck, privileges

# The head of the installed code. A new migration must say here how its copies are checked
# (the test of this module compares it with the last migration).
CURRENT = "0013"
# The older heads that the retained copies can still have, each with its snapshot: 0012 since
# F5-K2d, 0011 since F5-K2a, 0010 since F5-K1b, 0008 since F5-E5a, 0007 since F5-E3b, 0006 since
# F5-E2b, 0005 since F5-E1b (F5E1-11), and 0004 while a copy of it is kept. No copy has the head
# 0009: it is installed together with 0010 (F5-E7).
HISTORICAL = ("0012", "0011", "0010", "0008", "0007", "0006", "0005", "0004")

Attributes = dict[str, tuple[bool, int, list[str]]]


class UnknownHead(ValueError):
    pass


@dataclass(frozen=True)
class Policy:
    head: str
    roles_sql: Path
    catalog_json: Path
    grants: list[privileges.Grant]
    attributes: Attributes
    login_roles: tuple[str, ...]

    @property
    def tolerated(self) -> Attributes:
        """The roles of the installed code that this head did not have, or had with other
        attributes, with those that they have if the global objects bring them."""
        return {
            name: expected
            for name, expected in pgcheck.EXPECTED_ATTRIBUTES.items()
            if self.attributes.get(name) != expected
        }


def head_of(manifest: Mapping[str, Any]) -> str:
    """The single head of migrations that a hot copy recorded (``versiones.alembic``)."""
    versions = manifest.get("versiones")
    heads = versions.get("alembic") if isinstance(versions, Mapping) else None
    if not isinstance(heads, list) or len(heads) != 1 or not isinstance(heads[0], str):
        raise UnknownHead(f"the hot copy records no single head of migrations: {heads!r}")
    return heads[0]


def for_head(head: str, repo: Path) -> Policy:
    if head == CURRENT:
        return Policy(
            head=head,
            roles_sql=repo / "sql" / "roles.sql",
            catalog_json=repo / "sql" / "security_definer_catalog.json",
            grants=pgcheck.policy_grants(repo),
            attributes=dict(pgcheck.EXPECTED_ATTRIBUTES),
            login_roles=LOGIN_ROLES,
        )
    if head not in HISTORICAL:
        raise UnknownHead(f"no expectations for a hot copy of the head {head!r}")
    snapshot = repo / "sql" / "historico" / head
    data = json.loads((snapshot / "politica.json").read_text(encoding="utf-8"))
    if data.get("cabeza") != head:
        raise UnknownHead(f"the snapshot of {head} says it is of {data.get('cabeza')!r}")
    return Policy(
        head=head,
        roles_sql=snapshot / "roles.sql",
        catalog_json=snapshot / "security_definer_catalog.json",
        grants=[(str(r), str(p), str(k), str(t)) for r, p, k, t in data["permisos"]],
        attributes={
            str(name): (bool(login), int(limit), [str(c) for c in config])
            for name, (login, limit, config) in data["atributos"].items()
        },
        login_roles=tuple(str(name) for name in data["roles_con_login"]),
    )


def for_manifest(manifest: Mapping[str, Any], repo: Path) -> Policy:
    return for_head(head_of(manifest), repo)
