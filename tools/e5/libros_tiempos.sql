-- E5 (02 §13.2): B1 and the L of D26: P - M and reception - P of the books of obu, in ms, by market and depth.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
WITH t AS (
  SELECT market, depth,
         extract(epoch FROM published_at) * 1000 - exchange_ns / 1e6 AS p_menos_m,
         extract(epoch FROM received_at - published_at) * 1000 AS recepcion_menos_p
  FROM market.depth_snapshots
  WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1 AND published_at IS NOT NULL
)
SELECT market, depth, count(*) AS libros,
       count(p_menos_m) AS con_m,
       count(*) FILTER (WHERE p_menos_m < 0) AS m_despues_de_p,
       min(p_menos_m) AS pm_min,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY p_menos_m) AS pm_p50,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY p_menos_m) AS pm_p99,
       percentile_cont(0.999) WITHIN GROUP (ORDER BY p_menos_m) AS pm_p999,
       max(p_menos_m) AS pm_max,
       min(recepcion_menos_p) AS rp_min,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY recepcion_menos_p) AS rp_p50,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY recepcion_menos_p) AS rp_p99,
       percentile_cont(0.999) WITHIN GROUP (ORDER BY recepcion_menos_p) AS rp_p999,
       max(recepcion_menos_p) AS rp_max
FROM t GROUP BY market, depth ORDER BY market, depth
) TO STDOUT WITH (FORMAT csv, HEADER);
