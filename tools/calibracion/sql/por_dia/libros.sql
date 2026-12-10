-- F4-E4 (02 §6.11.3): the book of each minute, of both channels (5 and 50 levels; the tool
-- keeps one per instrument), only with effective validity (§3.5): the snapshot of a minute is
-- the last of its valida slots, and it is left out when a late book of its channel covers that
-- slot, as market.store.slot_states does. For the UTC day :'dia' inside the window
-- [2026-11-19 22:10, 2026-12-20 00:00) UTC. Read-only; run by tools/calibracion/extraer.sh.
COPY (
SELECT c.market, c.symbol, c.depth, c.minute_start, c.slot_start, c.sequence, c.published_at,
       c.bids, c.asks
FROM market.depth_snapshots AS c
WHERE c.minute_start >= '2026-11-19 22:10:00+00' AND c.minute_start < '2026-12-20 00:00:00+00'
  AND c.minute_start >= :'dia'::date AND c.minute_start < :'dia'::date + 1
  AND (c.market, c.symbol) IN (SELECT u.market, u.symbol FROM market.universe_snapshots AS u
       WHERE u.in_universe AND u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                                                 WHERE evaluated_at < '2026-12-20 00:00:00+00'))
  AND NOT EXISTS (
      SELECT 1 FROM market.depth_late_books AS l
      WHERE l.market = c.market AND l.symbol = c.symbol AND l.depth = c.depth
        AND l.first_slot_start <= c.slot_start AND l.last_slot_start >= c.slot_start)
ORDER BY c.market, c.symbol, c.depth, c.minute_start
) TO STDOUT WITH (FORMAT csv, HEADER);
