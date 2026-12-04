-- E5 (02 §13.2): B2: how many minutes had each count of messages of the mark channel.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT market, flow_state, messages AS mensajes, count(*) AS minutos
FROM market.data_quality_minute
WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1 AND channel = 'mark-price'
GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
