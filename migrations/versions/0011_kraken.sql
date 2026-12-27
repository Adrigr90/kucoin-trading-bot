-- Phase 5, stage F5-K1b: the recorder of Kraken (02 §7.10). Runs as kbot_owner, in the one
-- transaction of the migration, except the statement that gives the function to its owner
-- kbot_fn_owner (at the end).
--
-- Kraken is recorded in a database of its own, with these same migrations. No table says of which
-- exchange a row is: the database does, and nothing of KuCoin's changes with this migration.

-- The exchange of this database, and up to which level of a book its own protocol proves it
-- (§7.10.3 and §7.10.5): each message of KuCoin brings the whole book; the checksum of Kraken
-- covers ten levels. The one row is of the migration and goes in every copy, so a copy that is
-- restored with another name is still of its exchange.
CREATE TABLE market.exchange (
    singleton bool NOT NULL PRIMARY KEY DEFAULT true CHECK (singleton),
    name text NOT NULL CHECK (name IN ('kucoin', 'kraken')),
    book_levels int2 NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (
        (name = 'kucoin' AND book_levels = 50) OR (name = 'kraken' AND book_levels = 10)
    )
);

INSERT INTO market.exchange (name, book_levels)
SELECT
    CASE WHEN current_database() = 'kbot_kraken' THEN 'kraken' ELSE 'kucoin' END,
    CASE WHEN current_database() = 'kbot_kraken' THEN 10 ELSE 50 END;

CREATE TRIGGER exchange_solo_insercion
    BEFORE UPDATE OR DELETE ON market.exchange
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER exchange_sin_vaciado
    BEFORE TRUNCATE ON market.exchange
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();

-- KR14: until F5-K2 gives the simulator and the risk the rules of Kraken, its candles and its
-- books execute nothing, so no account can be opened where they are.
CREATE FUNCTION trading.reject_foreign_account() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
BEGIN
    IF (SELECT e.name FROM market.exchange AS e) IS DISTINCT FROM 'kucoin' THEN
        RAISE EXCEPTION 'KR14 | no account can be opened in the database of this exchange';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER paper_accounts_de_su_exchange
    BEFORE INSERT ON trading.paper_accounts
    FOR EACH ROW EXECUTE FUNCTION trading.reject_foreign_account();

-- KR8: where the mark and the index of Kraken come from (§7.10.6). The mark, from the 60 seconds of
-- its history; the index, the candle that Kraken gives, without samples to build it again.
ALTER TABLE market.candles DROP CONSTRAINT candles_evidence_check;
ALTER TABLE market.candles ADD CONSTRAINT candles_evidence_check CHECK (evidence IN (
    'vela_cruzada_consistente', 'vela_cruzada_discrepante', 'vela_rest_suficiente',
    'construida_flujo', 'reconstruida_classic', 'segundos_exchange', 'vela_exchange'
));
ALTER TABLE market.candles DROP CONSTRAINT candles_check1;
ALTER TABLE market.candles ADD CONSTRAINT candles_check1 CHECK (
    (series = 'last' AND volume IS NOT NULL AND turnover IS NOT NULL AND samples IS NULL
        AND flow_channel IS NOT NULL AND flow_channel = 'trade' AND flow_state IS NOT NULL
        AND ((state = 'cerrada_cruzada' AND evidence = 'vela_cruzada_consistente'
                AND flow_state = 'S1'
                AND ((ws_volume IS NOT NULL AND ws_turnover IS NOT NULL)
                    OR (volume = 0 AND turnover = 0 AND ws_volume IS NULL
                        AND ws_turnover IS NULL)))
            OR (state = 'discrepante' AND evidence = 'vela_cruzada_discrepante'
                AND flow_state = 'S1')
            OR (state = 'cerrada_rest' AND evidence = 'vela_rest_suficiente'
                AND flow_state IN ('S2', 'S3') AND ws_volume IS NULL AND ws_turnover IS NULL)))
    OR (series IN ('mark', 'index') AND market = 'FUTURES' AND volume IS NULL
        AND turnover IS NULL AND ws_volume IS NULL AND ws_turnover IS NULL
        AND state = 'cerrada_propia'
        AND ((samples IS NOT NULL AND samples = 60
                AND ((evidence = 'construida_flujo' AND flow_channel IS NOT NULL
                        AND flow_channel = 'mark-price' AND flow_state IS NOT NULL
                        AND flow_state = 'S1')
                    OR (series = 'index' AND evidence = 'reconstruida_classic'
                        AND flow_channel IS NULL AND flow_state IS NULL)
                    OR (series = 'mark' AND evidence = 'segundos_exchange'
                        AND flow_channel IS NULL AND flow_state IS NULL)))
            OR (series = 'index' AND evidence = 'vela_exchange' AND samples IS NULL
                AND flow_channel IS NULL AND flow_state IS NULL)))
);

-- KR9: where a settled rate comes from: the one in force, as the channel gives it, or the public
-- history. When it is known is its recorded_at. KuCoin's are without it.
ALTER TABLE market.funding_rates ADD COLUMN origen text;
ALTER TABLE market.funding_rates ADD CONSTRAINT funding_rates_origen_check CHECK (
    origen IS NULL OR (kind = 'liquidado' AND origen IN ('vigente', 'historia'))
);

-- KR12: the time of a mark of Kraken, whole, in ns. kucoin_time is in ms, as everything that reads
-- a mark expects, and is this one without its fraction. KuCoin's are without it.
ALTER TABLE market.feed_marks ADD COLUMN hora_ns text;
ALTER TABLE market.feed_marks ADD CONSTRAINT feed_marks_hora_ns_check CHECK (
    hora_ns IS NULL OR (
        hora_ns ~ '^(0|[1-9][0-9]*)$'
        AND hora_ns::numeric >= kucoin_time::numeric * 1000000
        AND hora_ns::numeric < (kucoin_time::numeric + 1) * 1000000
    )
);

REVOKE ALL ON FUNCTION trading.reject_foreign_account() FROM PUBLIC;
-- The archive, the retirement and the upload look at whose base it is before they act (KI1).
GRANT SELECT ON TABLE market.exchange
    TO kbot_ingest, kbot_archive, kbot_retire, kbot_upload, kbot_fn_owner;

RESET ROLE;
ALTER FUNCTION trading.reject_foreign_account() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
