-- F4-E4 (02 §6.11.3): the 1-minute candles of the series last, Spot and Futures, of the
-- instruments of the last universe before C, for the UTC day :'dia' inside the window
-- [2026-11-19 22:10, 2026-12-20 00:00) UTC. Read-only; run by tools/calibracion/extraer.sh.
COPY (
SELECT c.market, c.symbol, c.open_time, c.open, c.high, c.low, c.close, c.state
FROM market.candles AS c
WHERE c.series = 'last'
  AND c.open_time >= '2026-11-19 22:10:00+00' AND c.open_time < '2026-12-20 00:00:00+00'
  AND c.open_time >= :'dia'::date AND c.open_time < :'dia'::date + 1
  AND (c.market, c.symbol) IN (SELECT u.market, u.symbol FROM market.universe_snapshots AS u
       WHERE u.in_universe AND u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                                                 WHERE evaluated_at < '2026-12-20 00:00:00+00'))
ORDER BY c.market, c.symbol, c.open_time
) TO STDOUT WITH (FORMAT csv, HEADER);
