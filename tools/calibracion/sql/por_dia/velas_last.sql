-- F4-E4 (02 §6.11.3 and §6.11.13): the 1-minute candles of the series last, Spot and Futures,
-- of the instruments of the last universe before C, for the UTC day :'dia' inside the window
-- [2026-11-19 22:10, 2026-12-20 00:00) UTC. A discrepante one brings in "otras" every candle
-- that the WebSocket gave of its minute, in time or late, as [high, low, close] texts. After
-- them, the minutes without a candle, with their status and no price. It is one statement, so
-- that a candle, its others and the statuses are of the same instant. Read-only; run by
-- tools/calibracion/extraer.sh.
COPY (
WITH u AS MATERIALIZED (
    SELECT s.market, s.symbol FROM market.universe_snapshots AS s
    WHERE s.in_universe AND s.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                                              WHERE evaluated_at < '2026-12-20 00:00:00+00')
)
SELECT c.market, c.symbol, c.open_time, c.open, c.high, c.low, c.close, c.state,
       CASE WHEN c.state = 'discrepante' THEN (
           SELECT json_agg(json_build_array(o.high::text, o.low::text, o.close::text)
                           ORDER BY o.published_at, o.high, o.low, o.close)
           FROM (SELECT w.high, w.low, w.close, w.published_at FROM market.ws_candles AS w
                 WHERE w.market = c.market AND w.symbol = c.symbol AND w.open_time = c.open_time
                   AND w.open_time >= :'dia'::date AND w.open_time < :'dia'::date + 1
                 UNION ALL
                 SELECT l.high, l.low, l.close, l.published_at FROM market.late_ws_candles AS l
                 WHERE l.market = c.market AND l.symbol = c.symbol AND l.open_time = c.open_time
                   AND l.open_time >= :'dia'::date AND l.open_time < :'dia'::date + 1) AS o
       ) END AS otras
FROM market.candles AS c
WHERE c.series = 'last'
  AND c.open_time >= '2026-11-19 22:10:00+00' AND c.open_time < '2026-12-20 00:00:00+00'
  AND c.open_time >= :'dia'::date AND c.open_time < :'dia'::date + 1
  AND (c.market, c.symbol) IN (SELECT u.market, u.symbol FROM u)
UNION ALL
SELECT m.market, m.symbol, m.minute_start, NULL, NULL, NULL, NULL, m.status, NULL
FROM market.minute_status AS m
WHERE m.status <> 'datos'
  AND m.minute_start >= '2026-11-19 22:10:00+00' AND m.minute_start < '2026-12-20 00:00:00+00'
  AND m.minute_start >= :'dia'::date AND m.minute_start < :'dia'::date + 1
  AND (m.market, m.symbol) IN (SELECT u.market, u.symbol FROM u)
  AND NOT EXISTS (SELECT 1 FROM market.candles AS c
                  WHERE c.series = 'last' AND c.market = m.market AND c.symbol = m.symbol
                    AND c.open_time = m.minute_start
                    AND c.open_time >= :'dia'::date AND c.open_time < :'dia'::date + 1)
ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
