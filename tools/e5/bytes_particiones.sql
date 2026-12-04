-- E5 (02 §13.2): The bytes of each table on that day: its partition, with its indexes and TOAST.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT p.relname AS tabla, c.relname AS particion,
       pg_total_relation_size(c.oid) AS bytes, c.reltuples::bigint AS filas_estimadas
FROM pg_inherits i
JOIN pg_class c ON c.oid = i.inhrelid
JOIN pg_class p ON p.oid = i.inhparent
JOIN pg_namespace n ON n.oid = p.relnamespace
WHERE n.nspname = 'market' AND c.relkind = 'r'
  AND c.relname = p.relname || '_p' || to_char(:'dia'::date, 'YYYYMMDD')
ORDER BY 1
) TO STDOUT WITH (FORMAT csv, HEADER);
