-- F4-E4 (02 §6.11.3, F4E4-05 and F4E4-14): every observation of market.instruments of the
-- instruments of the last universe before C, up to the extraction itself (those after C only
-- decide whether a book is a sample), with only the columns the calibration needs and, of the
-- Futures raw, firstOpenDate. No fee field: the recorder does not version them.
-- Read-only; run once by tools/calibracion/extraer.sh.
COPY (
SELECT c.market, c.symbol, c.observed_at, c.tick_size, c.quantity_step, c.multiplier,
       CASE WHEN c.market = 'FUTURES' THEN c.raw ->> 'firstOpenDate' END AS first_open_date
FROM market.instruments AS c
WHERE (c.market, c.symbol) IN (SELECT u.market, u.symbol FROM market.universe_snapshots AS u
       WHERE u.in_universe AND u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                                                 WHERE evaluated_at < '2026-12-20 00:00:00+00'))
ORDER BY c.market, c.symbol, c.observed_at
) TO STDOUT WITH (FORMAT csv, HEADER);
