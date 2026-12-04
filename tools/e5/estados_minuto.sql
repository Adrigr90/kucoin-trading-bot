-- E5 (02 §13.2): H12: each combination of the terminal state, the candle state and the flow state.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT status, candle_state, flow_state, count(*) AS minutos
FROM market.minute_status
WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
