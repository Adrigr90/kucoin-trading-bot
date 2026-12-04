-- E5 (02 §13.2): The rows of each depth table by instrument and depth, to share the bytes out.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT 'depth_snapshots' AS tabla, market, symbol, depth, count(*) AS filas
FROM market.depth_snapshots WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1 GROUP BY 2, 3, 4
UNION ALL
SELECT 'depth_metrics', market, symbol, depth, count(*)
FROM market.depth_metrics WHERE slot_start >= :'dia'::date AND slot_start < :'dia'::date + 1 GROUP BY 2, 3, 4
UNION ALL
SELECT 'depth_slot_status', market, symbol, depth, count(*)
FROM market.depth_slot_status WHERE slot_start >= :'dia'::date AND slot_start < :'dia'::date + 1 GROUP BY 2, 3, 4
ORDER BY 1, 2, 3, 4
) TO STDOUT WITH (FORMAT csv, HEADER);
