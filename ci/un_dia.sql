-- CI only: the rows of one day in four tables of the market, as the recorder writes them, for the
-- cycle of the two installations (ci/dos_instalaciones.sh). As postgres:
--
--   psql -v dia=2027-01-01 -v contrato=PFXBTUSD -f ci/un_dia.sql
SET SESSION AUTHORIZATION kbot_ingest;
SET timezone = 'UTC';
BEGIN;
INSERT INTO market.depth_slot_status (
    market, symbol, depth, slot_start, state, sequence, snapshot_age_ms
)
SELECT
    'FUTURES', :'contrato', 5, :'dia'::timestamptz + n * interval '10 seconds', 'valida', n + 1, 0
FROM generate_series(0, 8639) AS n;
INSERT INTO market.depth_metrics (
    market, symbol, depth, slot_start, best_bid, best_ask, mid, spread, bid_levels, ask_levels,
    bid_quantity, ask_quantity, bid_notional, ask_notional, bid_notional_10bps,
    ask_notional_10bps, bid_notional_50bps, ask_notional_50bps, bid_deepest_price,
    ask_deepest_price
)
SELECT
    'FUTURES', :'contrato', 5, :'dia'::timestamptz + n * interval '10 seconds', 100, 101, 100.50, 1,
    1, 1, 2, 3, 71399.54766000000000000000000000000, 123456789012345678901234567890.5, 0, 0, 0, 0,
    100, 101
FROM generate_series(0, 8639) AS n;
INSERT INTO market.depth_snapshots (
    market, symbol, depth, minute_start, slot_start, sequence, published_at, received_at, bids, asks
)
SELECT
    'FUTURES', :'contrato', 5, m, m, 1, m + interval '1 second', m + interval '2 seconds',
    '[["100.50", "2"]]', '[["101", "3"]]'
FROM (
    SELECT :'dia'::timestamptz + n * interval '1 minute' AS m FROM generate_series(0, 1439) AS n
) AS minutos;
INSERT INTO market.data_quality_minute (
    market, symbol, channel, minute_start, flow_state, messages, anomalies, sequence_breaks,
    reconnections
)
SELECT
    'FUTURES', :'contrato', 'obu5', :'dia'::timestamptz + n * interval '1 minute', 'S1', 6, 0, 0, 0
FROM generate_series(0, 1439) AS n;
COMMIT;
