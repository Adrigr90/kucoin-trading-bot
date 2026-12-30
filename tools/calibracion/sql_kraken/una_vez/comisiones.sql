-- F5-K2c (02 §7.12.6): the last daily capture of Kraken's fees before the cut: its answers as
-- they came, with their index. Read-only; run once by tools/calibracion/extraer_kraken.sh.
COPY (
SELECT f.received_at, f.body_sha256, f.body
FROM trading.fee_observations AS f
WHERE f.source = 'captura_diaria'
  AND f.received_at = (SELECT max(o.received_at) FROM trading.fee_observations AS o
                       WHERE o.source = 'captura_diaria'
                         AND o.received_at < '2026-12-20 00:00:00+00')
) TO STDOUT WITH (FORMAT csv, HEADER);
