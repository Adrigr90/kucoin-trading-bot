-- F4-E4 (02 §6.11.3): the last universe evaluated before C = 2026-12-20 00:00 UTC: which
-- instruments are calibrated. Read-only; run once by tools/calibracion/extraer.sh.
COPY (
SELECT u.evaluated_at, u.market, u.symbol, u.rank, u.in_universe, u.l50_candidate
FROM market.universe_snapshots AS u
WHERE u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots
                        WHERE evaluated_at < '2026-12-20 00:00:00+00')
ORDER BY u.market, u.rank
) TO STDOUT WITH (FORMAT csv, HEADER);
