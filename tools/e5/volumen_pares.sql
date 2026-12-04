-- E5 (02 §13.2): B8, H06 and H17: each minute with both sources, REST and the sum of the WebSocket. The one extraction by minute: the tolerances need the pairs.
-- Read-only, for the UTC day :'dia'; run by tools/e5/extraer.sh.
COPY (
SELECT market, symbol, open_time, state, evidence, volume, ws_volume, turnover, ws_turnover
FROM market.candles
WHERE series = 'last' AND open_time >= :'dia'::date AND open_time < :'dia'::date + 1
  AND evidence IN ('vela_cruzada_consistente', 'vela_cruzada_discrepante')
ORDER BY market, symbol, open_time
) TO STDOUT WITH (FORMAT csv, HEADER);
