-- E5 (02 §13.2): B1 and point 87: each known sequence C of a channel against the previous
-- known one, skipping the intervals without a book (desconectado, no_recibida), and saying
-- whether a disconnection lay between them (E5-09). The previous known sequence may be on
-- the day before: the query looks one day back, and counts only the pairs of :'dia'. A gap
-- of more than a day without any known sequence is not compared.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
WITH s AS (
  SELECT market, symbol, depth, slot_start, sequence,
         count(*) FILTER (WHERE state = 'desconectado') OVER (
           PARTITION BY market, symbol, depth ORDER BY slot_start) AS cortes
  FROM market.depth_slot_status
  WHERE slot_start >= :'dia'::date - 1 AND slot_start < :'dia'::date + 1
), conocidas AS (
  SELECT market, symbol, depth, slot_start, sequence,
         lag(sequence) OVER w AS anterior,
         cortes <> lag(cortes) OVER w AS tras_desconexion
  FROM s
  WHERE sequence IS NOT NULL
  WINDOW w AS (PARTITION BY market, symbol, depth ORDER BY slot_start)
)
SELECT market, depth, tras_desconexion,
       count(*) AS pares,
       count(*) FILTER (WHERE sequence = anterior) AS iguales,
       count(*) FILTER (WHERE sequence > anterior) AS suben,
       count(*) FILTER (WHERE sequence < anterior) AS bajan
FROM conocidas
WHERE anterior IS NOT NULL AND slot_start >= :'dia'::date
GROUP BY market, depth, tras_desconexion ORDER BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv, HEADER);
