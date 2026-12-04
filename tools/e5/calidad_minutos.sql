-- E5 (02 §13.2): B2, B31 and point 87: messages, sequence breaks and reconnections by channel and state.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT market, channel, flow_state, count(*) AS minutos,
       sum(messages) AS mensajes, min(messages) AS mensajes_min, max(messages) AS mensajes_max,
       sum(anomalies) AS anomalias, sum(sequence_breaks) AS saltos,
       sum(reconnections) AS reconexiones
FROM market.data_quality_minute
WHERE minute_start >= :'dia'::date AND minute_start < :'dia'::date + 1
GROUP BY market, channel, flow_state ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
