-- E5 (02 §13.2): H13: how many instruments were in the universe, from the last evaluation of the day.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT market, evaluated_at, count(*) FILTER (WHERE in_universe) AS en_universo,
       count(*) FILTER (WHERE l50_candidate) AS candidatos_l50
FROM market.universe_snapshots
WHERE evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                      WHERE evaluated_at >= :'dia'::date AND evaluated_at < :'dia'::date + 1)
GROUP BY 1, 2 ORDER BY 1
) TO STDOUT WITH (FORMAT csv, HEADER);
