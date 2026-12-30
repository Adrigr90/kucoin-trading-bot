"""What the journal of the trades has to add up to (02 §7.8.5): J1 and J2, of one account whose
positions were all opened by an intent. The tests of the lives of the broker end with it."""

from __future__ import annotations

import psycopg

RESULT = ("realized_pnl", "liquidation_loss", "fees", "funding")
HELD = ("cash_free", "cash_reserved", "futures_margin", "spot_cost", "dust_cost")
OF_KINDS = (
    "SELECT coalesce(sum(p.amount), 0) FROM ledger.postings p"
    " JOIN ledger.accounts a ON a.ledger_account_id = p.ledger_account_id"
    " WHERE p.paper_account_id = %s AND a.kind = ANY(%s)"
)


def cuadra(conn: psycopg.Connection, paper: int) -> None:
    """J1: each intent of entry once, and each position of the ledger in one row and no more. J2:
    what the rows say, with what is of no position, is how much the account has changed."""

    def column(sql: str, *args: object) -> list[object]:
        return [row[0] for row in conn.execute(sql, args).fetchall()]

    rows = conn.execute(
        "SELECT intent_id, position_id, realized_pnl + liquidation_loss + fees + funding, total"
        " FROM trading.trade_journal WHERE paper_account_id = %s",
        (paper,),
    ).fetchall()
    asked = column(
        "SELECT intent_id FROM trading.intents WHERE paper_account_id = %s AND kind = 'entrada'",
        paper,
    )
    assert sorted(row[0] for row in rows) == sorted(asked), f"J1 | {rows}, of {asked}"
    booked = column(
        "SELECT DISTINCT position_id FROM ledger.events WHERE paper_account_id = %s"
        " AND position_id IS NOT NULL",
        paper,
    )
    places = [row[1] for row in rows if row[1] is not None]
    assert len(places) == len(set(places)), f"J1 | a position in two rows: {places}"
    assert set(booked) <= set(places), f"J1 | {booked}, and the rows have {places}"
    assert all(row[2] == row[3] for row in rows), f"J2 | a total that is not of its parts: {rows}"
    ((outside,),) = conn.execute(
        OF_KINDS + " AND p.label_position_id IS NULL", (paper, list(RESULT))
    ).fetchall()
    ((held,),) = conn.execute(OF_KINDS, (paper, [*HELD, "deficit_simulado"])).fetchall()
    ((capital,),) = conn.execute(OF_KINDS, (paper, ["capital_inicial"])).fetchall()
    total = sum(row[3] for row in rows)
    assert total - outside == held + capital, f"J2 | {total} and {outside}, of {held + capital}"
