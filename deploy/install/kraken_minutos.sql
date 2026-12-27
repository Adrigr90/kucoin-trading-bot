-- kbot (02 §7.11.6, step 8): the minutes of Kraken's recorder since an instant. One line for each
-- minute whose candles are due: the minute, the contracts of the universe with their last candle
-- closed, those of them whose two sources do not agree, and whether with it there are ten minutes
-- in a row with every contract closed and none that disagrees.
--
--   psql -X -At -v desde='2027-01-04 10:00:00+00' -f kraken_minutos.sql
--
-- The universe is that of the 20 contracts: a minute with fewer is not complete, whatever it says.
WITH vigente AS (
    SELECT DISTINCT ON (u.symbol) u.symbol, u.in_universe
    FROM market.universe_snapshots AS u
    WHERE u.evaluated_at = (SELECT max(evaluated_at) FROM market.universe_snapshots)
    ORDER BY u.symbol
), minutos AS (
    SELECT m AS minuto
    FROM generate_series(
        date_trunc('minute', :'desde'::timestamptz) + interval '1 minute',
        date_trunc('minute', now()) - interval '3 minutes',
        interval '1 minute'
    ) AS m
), contados AS (
    SELECT
        m.minuto,
        count(c.symbol) AS cerrados,
        count(c.symbol) FILTER (WHERE c.state = 'discrepante') AS discrepantes
    FROM minutos AS m
    CROSS JOIN vigente AS v
    LEFT JOIN market.candles AS c
        ON c.series = 'last' AND c.market = 'FUTURES' AND c.symbol = v.symbol
        AND c.open_time = m.minuto
    WHERE v.in_universe
    GROUP BY m.minuto
)
SELECT
    to_char(minuto AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
    cerrados,
    discrepantes,
    bool_and(cerrados = 20 AND discrepantes = 0) OVER diez AND count(*) OVER diez = 10
FROM contados
WINDOW diez AS (ORDER BY minuto ROWS 9 PRECEDING)
ORDER BY minuto;
