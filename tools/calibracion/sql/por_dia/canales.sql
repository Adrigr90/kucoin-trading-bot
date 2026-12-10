-- F4-E4 (02 §6.11.3): for the choice of one book channel per instrument, how many 10-second
-- slots of each channel have a terminal state, whatever it is, for the UTC day :'dia' inside
-- the window [2026-11-19 22:10, 2026-12-20 00:00) UTC. Read-only; run by extraer.sh.
COPY (
SELECT c.market, c.symbol, c.depth, count(*) AS intervalos
FROM market.depth_slot_status AS c
WHERE c.slot_start >= '2026-11-19 22:10:00+00' AND c.slot_start < '2026-12-20 00:00:00+00'
  AND c.slot_start >= :'dia'::date AND c.slot_start < :'dia'::date + 1
  AND (c.market, c.symbol) IN (SELECT u.market, u.symbol FROM market.universe_snapshots AS u
       WHERE u.in_universe AND u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                                                 WHERE evaluated_at < '2026-12-20 00:00:00+00'))
GROUP BY c.market, c.symbol, c.depth
ORDER BY c.market, c.symbol, c.depth
) TO STDOUT WITH (FORMAT csv, HEADER);
