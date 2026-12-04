-- E5 (02 §13.2): B1 and point 87: the sequence C of each channel, interval after interval, inside one connection and across a disconnection.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
WITH s AS (
  SELECT market, symbol, depth, slot_start, state, sequence,
         lag(sequence) OVER w AS anterior,
         bool_or(state = 'desconectado') OVER (
           PARTITION BY market, symbol, depth ORDER BY slot_start
           ROWS BETWEEN 6 PRECEDING AND CURRENT ROW) AS tras_desconexion
  FROM market.depth_slot_status
  WHERE slot_start >= :'dia'::date AND slot_start < :'dia'::date + 1
  WINDOW w AS (PARTITION BY market, symbol, depth ORDER BY slot_start)
)
SELECT market, depth, tras_desconexion,
       count(*) FILTER (WHERE sequence IS NOT NULL AND anterior IS NOT NULL) AS pares,
       count(*) FILTER (WHERE sequence = anterior) AS iguales,
       count(*) FILTER (WHERE sequence > anterior) AS suben,
       count(*) FILTER (WHERE sequence < anterior) AS bajan
FROM s GROUP BY market, depth, tras_desconexion ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
