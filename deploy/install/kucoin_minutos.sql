-- kbot (02 §7.11.6, step 10): the minutes that KuCoin's recorder lost between two instants. One
-- line for each: the minute, the futures with their mark of that minute, and why, as the recorder
-- noted it (nothing, if it did not). It is read with psql in the installed base, at 0005: the
-- tools of the new tree refuse it (KI1).
--
--   psql -X -At -v desde='2027-01-04 10:00:00+00' -v hasta='now' -f kucoin_minutos.sql
--
-- The mark tells it: it needs the 60 seconds of its flow, and nothing rebuilds it later, while the
-- index and the last candle are asked for again. Measured on 27 Dec 2026: 22 of 1,435 minutes
-- without it, the 22 inside a gap that the recorder had noted.
WITH minutos AS (
    SELECT m AS minuto
    FROM generate_series(
        date_trunc('minute', :'desde'::timestamptz) + interval '1 minute',
        date_trunc('minute', :'hasta'::timestamptz) - interval '6 minutes',
        interval '1 minute'
    ) AS m
), contados AS (
    SELECT m.minuto, count(c.symbol) AS marcas
    FROM minutos AS m
    LEFT JOIN market.candles AS c
        ON c.series = 'mark' AND c.market = 'FUTURES' AND c.open_time = m.minuto
    GROUP BY m.minuto
)
SELECT
    to_char(k.minuto AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
    k.marcas,
    (
        SELECT string_agg(DISTINCT g.cause, ' ')
        FROM market.data_gaps AS g
        WHERE g.market = 'FUTURES' AND g.channel = 'mark-price'
            AND g.start_at < k.minuto + interval '1 minute' AND g.end_at > k.minuto
    )
FROM contados AS k
WHERE k.marcas < 20
ORDER BY k.minuto;
