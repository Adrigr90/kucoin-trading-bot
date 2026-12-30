"""What a turn looks at besides the rows of its account (02 §7.8.6), in the PostgreSQL of the CI.

A turn is given again with what was recorded. Whatever it reads that is not recorded would make
the repetition another one, so each such reading is in a closed list, with why it is no matter.

Rules, as "LEn | what failed":
  LE1 a function that looks at the clock is in the list: the account is taken at one hour, and only
      five look at it again to decide;
  LE2 so is whoever reads the beats and the sessions, of which the base only keeps the last ones;
  LE3 only one looks for what was recorded later without saying until when.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import psycopg
import pytest

from tests.db.test_resultados import check
from tools.reproduccion.transiciones import AL_DIA

pytestmark = pytest.mark.db

SRC = Path(__file__).resolve().parents[2] / "src" / "kbot"
CLOCKS = r"\m(clock_timestamp|statement_timestamp|transaction_timestamp|now)\s*\("
KEPT = r"\m(heartbeats|sessions)\M"
BODIES = """
SELECT p.oid::regproc::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname IN ('config', 'market', 'trading', 'ledger', 'ops')
  AND regexp_replace(p.prosrc, '--[^\\n]*', '', 'g') ~ %s
"""
DECIDE = "it decides with a later hour, which its row keeps: the repeater gives it back"
NOBODY = "of no account: it takes none"
CLOCK = {
    "trading.lock_account": "the hour of the turn itself",
    "trading.assert_lock": "it only compares: that the account was taken in this transaction",
    "trading.consume": DECIDE,
    "trading.expire_reservation": DECIDE,
    "trading.release_reservation": DECIDE,
    "trading.check_exclusion": "it decides, and writes no row: given the hour of the reservation",
    "ops.begin_session": "of those that take no account: the broker has the hour of its turn",
    "ops.beat": "a beat, without the account",
    "trading.record_times": f"{DECIDE}; the alert of a path too long comes out of it (§7.7.10)",
    "trading.confirm_step": "an hour of measuring, out of the turn: its alert is of nobody's",
    "trading.record_fees": NOBODY,
    "ops.claim_events": NOBODY,
    "ops.fail_event": NOBODY,
    "ops.finish_event": NOBODY,
    "market.feed_keep": NOBODY,
    "market.object_results": NOBODY,
    "market.record_quiet": NOBODY,
    "market.record_readings": NOBODY,
    "market.seal_day": NOBODY,
}
BEATS = {
    "ops.begin_session": "it writes the last beat that it found in its row (after_beat)",
    "ops.beat": "it is the one that writes them",
    "ops.assert_session": "whether the session is its own: what the repeater gives it",
    "trading.consume": "after_evaluation of its broker's, which is of a turn",
    "procesos/tareas_riesgo.py": "the beat that goes in the photo and in the startup",
    "procesos/tareas_watchdog.py": "the watch of the watchdog: its action keeps its photo",
    "watchdog/resumen.py": "the daily summary: it only reads",
}


def bodies(conn: psycopg.Connection, pattern: str) -> set[str]:
    return {name for (name,) in conn.execute(BODIES, (pattern,)).fetchall()}


def test_who_looks_at_the_clock(admin: psycopg.Connection) -> None:
    found = bodies(admin, CLOCKS)
    check("LE1", found - CLOCK.keys() == set(), f"not in the list: {found - CLOCK.keys()}")
    check("LE1", CLOCK.keys() - found == set(), f"they no longer do: {CLOCK.keys() - found}")


def test_who_reads_the_beats_and_the_sessions(admin: psycopg.Connection) -> None:
    found = bodies(admin, KEPT)
    for path in sorted(SRC.rglob("*.py")):
        strings = [n.value for n in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
                   if isinstance(n, ast.Constant) and isinstance(n.value, str)]  # fmt: skip
        if any(re.search(r"\bops\s*\.\s*(heartbeats|sessions)\b", text) for text in strings):
            found.add(path.relative_to(SRC).as_posix())
    check("LE2", found - BEATS.keys() == set(), f"not in the list: {found - BEATS.keys()}")
    check("LE2", BEATS.keys() - found == set(), f"they no longer do: {BEATS.keys() - found}")


def test_what_says_that_a_life_is_up_to_date(admin: psycopg.Connection) -> None:
    """It looks for what was recorded after a batch without saying until when: the repeater takes
    away the same tables."""
    [(body,)] = admin.execute(
        "SELECT prosrc FROM pg_proc WHERE oid = 'trading.is_up_to_date(uuid,int8,timestamptz)'"
        "::regprocedure"
    ).fetchall()
    looked = body[body.index("RETURN NOT EXISTS") :]
    found = set(re.findall(r"FROM\s+(market\.\w+)", looked))
    check("LE3", found == AL_DIA.keys(), f"it looks at {found ^ AL_DIA.keys()}")
