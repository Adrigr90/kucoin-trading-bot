"""The rows that a test makes up with the foreign keys off, and what they leave behind.

A restore checks every foreign key again, and it copies the whole database of the tests: a row
that points at nothing makes the tests of the copies fail, far from here."""

from __future__ import annotations

from typing import Final

import psycopg

# Each foreign key of these schemas, with its columns in order.
CLAVES: Final = """
SELECT c.conrelid::regclass::text, c.confrelid::regclass::text,
       (SELECT array_agg(quote_ident(a.attname) ORDER BY k.n)
          FROM unnest(c.conkey) WITH ORDINALITY k (num, n)
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num),
       (SELECT array_agg(quote_ident(a.attname) ORDER BY k.n)
          FROM unnest(c.confkey) WITH ORDINALITY k (num, n)
          JOIN pg_attribute a ON a.attrelid = c.confrelid AND a.attnum = k.num)
  FROM pg_constraint c
 WHERE c.contype = 'f' AND c.conparentid = 0
   AND c.connamespace::regnamespace::text IN ('trading', 'ledger', 'market')
 ORDER BY 1, c.conname"""


def borra_huerfanas(conn: psycopg.Connection) -> int:
    """Deletes the rows that point at nothing, and then the ones that pointed at them."""
    claves = conn.execute(CLAVES).fetchall()
    total = 0
    while True:
        gone = 0
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = replica")
            for child, parent, own, theirs in claves:
                same = " AND ".join(f"p.{b} = c.{a}" for a, b in zip(own, theirs, strict=True))
                given = " AND ".join(f"c.{a} IS NOT NULL" for a in own)
                gone += conn.execute(
                    f"DELETE FROM {child} c WHERE {given}"
                    f" AND NOT EXISTS (SELECT 1 FROM {parent} p WHERE {same})"
                ).rowcount
        if not gone:
            return total
        total += gone
