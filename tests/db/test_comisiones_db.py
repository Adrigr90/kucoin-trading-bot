"""What svc-ingest keeps of the fees, with its own role (02 §7.7.9; F5-E6b). When it takes them is
in ``tests/unit/ingest/test_comisiones.py``. The rule, as "PR13 | what failed", is of 02 §7.7.11."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from kbot.capa.captura import identidades
from kbot.core.instancia import INSTANCE
from kbot.db.roles import connect_roles
from kbot.ingest.comisiones import RegistroDB, observacion
from tests.db.test_resultados import accepted, call, check, refused
from tests.unit.ingest.test_comisiones import three

pytestmark = pytest.mark.db

Connect = Callable[..., psycopg.Connection]
FEES = "SELECT market.record_fees(%s)"
OTHERS = "SELECT trading.record_fees(%s)"
PAIRS = """
SELECT o.source, p.market, p.symbol, p.identity
FROM trading.fee_observation_pairs p
JOIN trading.fee_observations o USING (source, received_at)
WHERE o.received_at = %s
"""


def una_captura(at: datetime) -> dict[str, Any]:
    """What the recorder would send, with its oldest answer received at ``at``."""
    given: dict[str, Any] = json.loads(observacion(three()))
    return given | {"received_at": at.isoformat()}


def test_the_recorder_keeps_a_capture_and_knows_when(
    admin: psycopg.Connection, connect: Connect
) -> None:
    with connect("kbot_ingest") as conn:
        dsn = conn.info.dsn
    registro = RegistroDB(dsn, INSTANCE)
    # later than any other test: the last one is of the whole base
    before = accepted("PR13", "the last", registro.ultima)
    at = call(admin, "SELECT clock_timestamp()")
    check("PR13", before is None or before < at, f"the last, from the future: {before}")
    given = json.dumps(una_captura(at))
    check("PR13", accepted("PR13", "it", lambda: registro.guardar(given)) is True, "not kept")
    check("PR13", registro.ultima() == at, f"the last is {registro.ultima()}, and not {at}")
    check("PR13", accepted("PR13", "again", lambda: registro.guardar(given)) is False, "twice")
    body = json.loads(given)["body"]
    files = {name: text.encode() for name, text in json.loads(body).items()}
    expected = {("captura_diaria", *pair, fee) for pair, fee in identidades(files).items()}
    found = set(admin.execute(PAIRS, (at,)).fetchall())
    check("PR13", found == expected and len(found) == 2, f"its pairs: {found}")


def test_only_its_own_captures_are_its_last_one(admin: psycopg.Connection) -> None:
    """The one of the calibration, or one put by hand, does not stop the daily one."""
    before = call(admin, "SELECT market.last_fees()")
    at = call(admin, "SELECT clock_timestamp()")
    other = una_captura(at) | {"source": f"otra_{uuid.uuid4().hex}".translate(DIGITS)}
    accepted("PR13", "another", lambda: call(admin, OTHERS, Jsonb(other)))
    check("PR13", call(admin, "SELECT market.last_fees()") == before, "the last one is another's")


def test_nobody_takes_the_name_of_another_source(admin: psycopg.Connection) -> None:
    at = call(admin, "SELECT clock_timestamp()")
    given = una_captura(at) | {"source": "trade_fees"}
    accepted("PR13", "a capture", lambda: call(admin, FEES, Jsonb(given)))
    sources = {row[0] for row in admin.execute(PAIRS, (at,)).fetchall()}
    check("PR13", sources == {"captura_diaria"}, f"kept as {sources}")


def test_the_recorder_has_nothing_else_of_trading(connect: Connect) -> None:
    """§9: neither its tables nor the function that writes them."""
    given = Jsonb(una_captura(datetime.now(UTC) - timedelta(seconds=1)))
    with connect("kbot_ingest") as conn:
        for what, sql, args in (
            ("the captures", "SELECT count(*) FROM trading.fee_observations", ()),
            ("its writer", OTHERS, (given,)),
        ):
            refused(
                "PR13",
                what,
                lambda s=sql, a=args: call(conn, s, *a),
                because="permission denied for schema trading",
            )
    for role in sorted({"kbot_strategy", "kbot_telegram", "kbot_broker"} & set(connect_roles())):
        with connect(role) as conn:
            refused("PR13", f"{role}", lambda c=conn: call(c, FEES, given), because="denied")


DIGITS = {ord(str(k)): "ghijklmnop"[k] for k in range(10)}
