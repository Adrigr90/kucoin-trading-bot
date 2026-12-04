-- E5 (02 §13.2): B2: by instrument (E5-13), how many minutes of each flow state had each count
-- of messages of the mark channel.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT market, symbol, flow_state, messages AS mensajes, count(*) AS minutos
FROM market.data_quality_minute
WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1 AND channel = 'mark-price'
GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4
) TO STDOUT WITH (FORMAT csv, HEADER);
