-- E5 (02 §13.2): The Parquet of the day, by table, from the newest generation of the archive.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT f.day, f.table_name AS tabla, f.row_count AS filas, f.bytes, f.generation_id
FROM market.archive_files f
WHERE f.day = :'dia'::date
  AND f.generation_id = (SELECT g.generation_id FROM market.archive_files g
                         WHERE g.day = :'dia'::date ORDER BY g.recorded_at DESC LIMIT 1)
ORDER BY 2
) TO STDOUT WITH (FORMAT csv, HEADER);
