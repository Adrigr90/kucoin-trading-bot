-- E5 (02 §13.2): H13: what closing a candle adds, its writing minus the end of its minute, in seconds.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
WITH t AS (
  SELECT market, evidence, state,
         extract(epoch FROM recorded_at - (open_time + interval '1 minute')) AS segundos
  FROM market.candles
  WHERE series = 'last' AND open_time >= :'dia'::date AND open_time < :'dia'::date + 1
)
SELECT market, evidence, state, count(*) AS velas,
       min(segundos) AS s_min,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY segundos) AS s_p50,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY segundos) AS s_p99,
       max(segundos) AS s_max
FROM t GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
