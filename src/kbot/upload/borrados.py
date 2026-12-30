"""The intentions of deleting a sealed-day copy of the bucket (02 §13.1, point 4, «E4c-4b»,
point 7).

A manifest is of its snapshot, so what it says never suffices to delete: the base decides.
kbot_upload has a role of its own, by ``peer``, with ``EXECUTE`` only on four
``SECURITY DEFINER`` functions and no table:

* ``authorize_day_copy_deletion`` checks, under the shared locks of the external copy and
  of the day copies, that the day is eligible with its external copy current, that every
  backing generation is of the day and current, that no copy is ``en_curso`` and none was
  published after the last one examined; then it records the intention and returns its
  id. It runs in its own ``READ COMMITTED`` transaction, committed before any ``DELETE``:
  from the intention on, the copy counts as deleted, however the request ends;
* ``pending_day_copy_deletions`` gives the intentions without an end, which each run
  finishes before authorizing anything new;
* ``end_day_copy_deletion`` records the end, ``borrada`` or ``no_existia``, idempotently;
* ``object_has_deletion_intent`` says whether a name has any intention: such a name is
  never uploaded again, and a copy that fixes it by class 1 is never admitted.

Every call opens its own connection: no lock is held during a request to OCI.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol

import psycopg

from kbot.core.instancia import INSTANCE
from kbot.db.conexion import connect
from kbot.db.roles import UPLOAD

DESTINATION = "cubo"
DESTINATIONS = ("cubo", "servidor")
DSN = f"{INSTANCE.dsn(UPLOAD)} connect_timeout=5"
RESULTS = ("borrada", "no_existia")


@dataclass(frozen=True)
class Pending:
    """An intention without an end: the objects of the copy with the identity of each,
    the ETag of its last listing, in the order they were authorized."""

    id: int
    day: date
    objects: tuple[str, ...]
    identities: tuple[str, ...]


class Authority(Protocol):
    def pending(self) -> list[Pending]: ...

    def authorize(
        self,
        day: date,
        objects: Sequence[str],
        identities: Sequence[str],
        generations: Sequence[str],
        last_run: int,
    ) -> int | None: ...

    def end(self, intention: int, result: str) -> None: ...

    def has_intent(self, name: str) -> bool: ...


def pending_of(item: Any) -> Pending:
    """One element of ``pending_day_copy_deletions``; anything else raises ValueError."""
    if not isinstance(item, dict):
        raise ValueError("an intention that is not an object")
    objects = item.get("objects")
    identities = item.get("identities")
    if (
        not isinstance(objects, list)
        or not isinstance(identities, list)
        or len(objects) != len(identities)
        or not objects
        or not all(isinstance(v, str) for v in (*objects, *identities))
    ):
        raise ValueError(f"intention {item.get('id')}: its objects and identities do not match")
    return Pending(
        id=int(item["id"]),
        day=date.fromisoformat(str(item["day"])),
        objects=tuple(objects),
        identities=tuple(identities),
    )


class PgAuthority:
    """The four functions for one destination: the bucket through the role ``kbot_upload``,
    the local day copies through ``kbot_backup``."""

    def __init__(self, dsn: str = DSN, destination: str = DESTINATION) -> None:
        if destination not in DESTINATIONS:
            raise ValueError(f"unknown destination {destination}")
        self.dsn = dsn
        self.destination = destination

    def _value(self, query: str, params: Sequence[Any]) -> Any:
        with connect(self.dsn, autocommit=True) as conn:
            row = conn.execute(query, params).fetchone()
        return None if row is None else row[0]

    def pending(self) -> list[Pending]:
        found = self._value(
            "SELECT market.pending_day_copy_deletions(%s::text)", (self.destination,)
        )
        if not isinstance(found, list):
            raise ValueError("pending_day_copy_deletions did not give a list")
        return [pending_of(item) for item in found]

    def authorize(
        self,
        day: date,
        objects: Sequence[str],
        identities: Sequence[str],
        generations: Sequence[str],
        last_run: int,
    ) -> int | None:
        """The authorization and the intention in one ``READ COMMITTED`` transaction,
        committed when this returns: only then may a ``DELETE`` go out."""
        with connect(self.dsn, autocommit=True) as conn:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            with conn.transaction():
                row = conn.execute(
                    "SELECT market.authorize_day_copy_deletion("
                    "%s::text, %s::date, %s::text[], %s::text[], %s::uuid[], %s::int8)",
                    (
                        self.destination,
                        day,
                        list(objects),
                        list(identities),
                        list(generations),
                        last_run,
                    ),
                ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    def end(self, intention: int, result: str) -> None:
        if result not in RESULTS:
            raise ValueError(f"an end is borrada or no_existia, not {result}")
        self._value("SELECT market.end_day_copy_deletion(%s::int8, %s::text)", (intention, result))

    def has_intent(self, name: str) -> bool:
        """Only a clear no lets the name be used: any other answer counts as an intention."""
        found = self._value(
            "SELECT market.object_has_deletion_intent(%s::text, %s::text)",
            (self.destination, name),
        )
        return found is not False
