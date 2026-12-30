-- Phase 5, stage F5-K2a (02 §7.12.7): the rules of Kraken in the simulator's base. In KuCoin's no
-- result changes (KS1).

-- KS5: every entry in the currency of its base, that its exchange gives: USD in Kraken, USDT in
-- KuCoin. The accounts of the ledger give the unit of each
-- posting (their foreign key), so it is enough to look at them.
ALTER TABLE ledger.accounts DROP CONSTRAINT accounts_asset_check;
ALTER TABLE ledger.accounts ADD CONSTRAINT accounts_asset_check CHECK (
    asset ~ '^[^:]+$' AND asset NOT IN ('USDT', 'USD')
);
ALTER TABLE ledger.accounts DROP CONSTRAINT accounts_check;
ALTER TABLE ledger.accounts ADD CONSTRAINT accounts_check CHECK (
    (
        kind IN (
            'cash_free', 'capital_inicial', 'realized_pnl', 'fees', 'funding',
            'liquidation_loss', 'deficit_simulado'
        )
        AND asset IS NULL AND position_id IS NULL AND order_id IS NULL
        AND unit IN ('USDT', 'USD') AND key = kind
    )
    OR (
        kind = 'cash_reserved'
        AND asset IS NULL AND position_id IS NULL AND order_id IS NOT NULL
        AND unit IN ('USDT', 'USD') AND key = kind || ':' || order_id
    )
    OR (
        kind = 'futures_margin'
        AND asset IS NULL AND position_id IS NOT NULL AND order_id IS NULL
        AND unit IN ('USDT', 'USD') AND key = kind || ':' || position_id
    )
    OR (
        kind = 'spot_cost'
        AND asset IS NOT NULL AND position_id IS NOT NULL AND order_id IS NULL
        AND unit IN ('USDT', 'USD') AND key = kind || ':' || asset || ':' || position_id
    )
    OR (
        kind = 'spot_qty'
        AND asset IS NOT NULL AND position_id IS NOT NULL AND order_id IS NULL
        AND unit = asset AND key = kind || ':' || asset || ':' || position_id
    )
    OR (
        kind IN ('mercado', 'fees_especie', 'dust')
        AND asset IS NOT NULL AND position_id IS NULL AND order_id IS NULL
        AND unit = asset AND key = kind || ':' || asset
    )
    OR (
        kind = 'dust_cost'
        AND asset IS NOT NULL AND position_id IS NULL AND order_id IS NULL
        AND unit IN ('USDT', 'USD') AND key = kind || ':' || asset
    )
);
CREATE FUNCTION ledger.check_currency() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ledger, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_moneda text := (
        SELECT CASE e.name WHEN 'kraken' THEN 'USD' ELSE 'USDT' END FROM market.exchange AS e
    );
BEGIN
    IF NEW.unit IS DISTINCT FROM NEW.asset AND NEW.unit IS DISTINCT FROM v_moneda THEN
        RAISE EXCEPTION 'KS5 | an account in %, and those of this base are in %', NEW.unit, v_moneda;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER accounts_de_su_moneda
    BEFORE INSERT ON ledger.accounts
    FOR EACH ROW EXECUTE FUNCTION ledger.check_currency();

-- KS6: an account takes only parameters of its exchange. A set says of which one it is; those
-- approved before there was another, that say nothing, are KuCoin's. It comes in the place of KR14,
-- that opened no account in Kraken's base.
DROP TRIGGER paper_accounts_de_su_exchange ON trading.paper_accounts;
CREATE FUNCTION trading.reject_foreign_parameters() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_base text := (SELECT e.name FROM market.exchange AS e);
    v_set text := coalesce(NEW.body::jsonb ->> 'exchange', 'kucoin');
BEGIN
    IF v_set IS DISTINCT FROM v_base THEN
        RAISE EXCEPTION 'KS6 | the parameters % are of %, and this base is of %', NEW.version, v_set,
            v_base;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER parameter_sets_de_su_exchange
    BEFORE INSERT ON trading.parameter_sets
    FOR EACH ROW EXECUTE FUNCTION trading.reject_foreign_parameters();

-- KS3 (§7.12.5): where a candle opens at the close of the one before, its extremes are not all of
-- its minute. It proves a trade past the price of a target only with an extreme past it and past
-- its own open. Where it opens with a trade nothing is looked at here: those before already did.
-- By a lot of the target, whether it is of a component or not, and by a crossing that a component
-- names without a lot.
CREATE FUNCTION trading.check_target_candle() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_minute timestamptz := date_trunc('minute', NEW.economic_at);
    v_position_id text;
    v_position record;
    v_price numeric;
    v_candle record;
BEGIN
    IF (SELECT e.name FROM market.exchange AS e) <> 'kraken' THEN
        RETURN NEW;
    END IF;
    IF TG_TABLE_NAME = 'component_events' THEN
        IF NEW.name NOT LIKE 'objetivo:vela:%' THEN
            RETURN NEW;
        END IF;
        v_position_id := NEW.position_id;
    ELSE
        IF NEW.kind <> 'limitada' OR NEW.trigger NOT LIKE 'vela:%' THEN
            RETURN NEW;
        END IF;
        SELECT o.position_id INTO v_position_id
        FROM trading.sim_orders o
        WHERE o.order_id = NEW.order_id;
    END IF;
    SELECT p.market, p.symbol, p.direction INTO v_position
    FROM trading.paper_positions p
    WHERE p.paper_account_id = NEW.paper_account_id AND p.position_id = v_position_id;
    SELECT o.limit_price INTO v_price
    FROM trading.sim_orders o
    WHERE o.paper_account_id = NEW.paper_account_id AND o.position_id = v_position_id
      AND o.class = 'objetivo';
    SELECT c.open, c.high, c.low INTO v_candle
    FROM market.candles c
    WHERE c.series = 'last' AND c.market = v_position.market AND c.symbol = v_position.symbol
      AND c.open_time = v_minute AND c.recorded_at <= NEW.released_at;
    IF (CASE v_position.direction
        WHEN 1 THEN v_candle.high > v_price AND v_candle.high > v_candle.open
        ELSE v_candle.low < v_price AND v_candle.low < v_candle.open
    END) IS NOT TRUE THEN
        RAISE EXCEPTION 'KS3 | the candle of % proves no trade past the target of %', v_minute,
            v_position_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER lots_con_su_vela
    BEFORE INSERT ON trading.lots
    FOR EACH ROW EXECUTE FUNCTION trading.check_target_candle();
CREATE TRIGGER component_events_con_su_vela
    BEFORE INSERT ON trading.component_events
    FOR EACH ROW EXECUTE FUNCTION trading.check_target_candle();

REVOKE ALL ON FUNCTION ledger.check_currency() FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.reject_foreign_parameters() FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.check_target_candle() FROM PUBLIC;
-- The processes look at whose base it is before they act (KI1), and the reading of the broker at
-- how its candles open.
GRANT SELECT ON TABLE market.exchange
    TO kbot_strategy, kbot_risk, kbot_broker, kbot_watchdog;

RESET ROLE;
ALTER FUNCTION ledger.check_currency() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.reject_foreign_parameters() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.check_target_candle() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;

-- Of kbot_fn_owner already: the one that KR14 leaves without its trigger, and two with another body,
-- that keep their owner and their rights.
RESET ROLE;
DROP FUNCTION trading.reject_foreign_account();
SET ROLE kbot_owner;
RESET ROLE;
-- As in the 0009, with the currency of the base.
CREATE OR REPLACE FUNCTION trading.release_reservation(
    p_paper_account int8, p_reservation uuid, p_outcome text, p_cause text
) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_now timestamptz := clock_timestamp();
    v_position text;
    v_order text := p_reservation::text;
    v_amount text;
    v_unit text := (
        SELECT CASE e.name WHEN 'kraken' THEN 'USD' ELSE 'USDT' END FROM market.exchange AS e
    );
    v_request text;
    v_context jsonb;
    v_event jsonb;
BEGIN
    SELECT r.position_id INTO v_position
    FROM trading.risk_reservations r
    WHERE r.reservation_id = p_reservation AND r.paper_account_id = p_paper_account;
    v_amount := trim_scale(trading.reserved_cash(p_paper_account, v_order))::text;
    v_request := format(
        '{"amount":"%s","at":"%s","event":"liberacion","final":true,"order":"%s","position":"%s"}',
        v_amount, to_char(v_now, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'), v_order, v_position
    );
    v_context := jsonb_build_object('position', v_position, 'asset', NULL, 'order', v_order);
    v_event := ledger.post_event(p_paper_account, jsonb_build_object(
        'event_id', 'liberacion:' || v_order,
        'kind', 'liberacion',
        'dedupe_key', 'liberacion:' || v_order,
        'request', v_request::jsonb,
        'request_sha256', encode(sha256(convert_to(v_request, 'UTF8')), 'hex'),
        'context', v_context,
        'entries', jsonb_build_array(jsonb_build_object(
            'ordinal', 0,
            'template', 'liberacion',
            'event_at', to_char(v_now, 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
            'context', v_context,
            'postings', jsonb_build_array(
                jsonb_build_object(
                    'kind', 'cash_reserved', 'asset', NULL, 'position', NULL, 'order', v_order,
                    'unit', v_unit, 'amount', '-' || v_amount, 'label', 'posicion',
                    'label_position', v_position
                ),
                jsonb_build_object(
                    'kind', 'cash_free', 'asset', NULL, 'position', NULL, 'order', NULL,
                    'unit', v_unit, 'amount', v_amount, 'label', 'posicion',
                    'label_position', v_position
                )
            ),
            'closes', jsonb_build_array(jsonb_build_object(
                'kind', 'cash_reserved', 'asset', NULL, 'position', NULL, 'order', v_order,
                'unit', v_unit
            )),
            'rounding', '[]'::jsonb,
            'origin_positions', '[]'::jsonb,
            'deficit', '0',
            'incident', false
        ))
    ));
    INSERT INTO trading.reservation_ends (
        paper_account_id, reservation_id, outcome, cause, ended_at, event_id
    )
    VALUES (
        p_paper_account, p_reservation, p_outcome, p_cause, v_now, v_event ->> 'event_id'
    );
    RETURN v_event ->> 'event_id';
END
$$;
SET ROLE kbot_owner;

-- As in the 0009, but for the multiplier: that of the contracts booked, which stays with them, and
-- not that of the instrument. In Kraken a contract is the step of its size (§7.12.4), and the step
-- of a contract may change with a position open.
RESET ROLE;
CREATE OR REPLACE FUNCTION trading.write_funding(
    p_paper_account int8, p_at timestamptz, p_component uuid, p_request jsonb, p_batch int8
) RETURNS text[]
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_id text := p_request ->> 'position_id';
    v_time timestamptz := (p_request ->> 'funding_time')::timestamptz;
    v_rate jsonb := p_request -> 'rate';
    v_mark jsonb := p_request -> 'mark';
    v_known timestamptz := (p_request ->> 'known_at')::timestamptz;
    v_confirmation int8 := (p_request ->> 'confirmation_us')::int8;
    v_event jsonb := nullif(p_request -> 'event', 'null');
    v_position trading.paper_positions%ROWTYPE;
    v_last trading.position_states%ROWTYPE;
    v_multiplier numeric;
    v_until timestamptz;
    v_supposed jsonb;
    v_amount numeric;
    v_ids text[] := '{}';
    v_posted jsonb;
    v_done bool;
BEGIN
    SELECT * INTO v_position
    FROM trading.paper_positions p
    WHERE p.paper_account_id = p_paper_account AND p.position_id = v_id;
    SELECT * INTO v_last
    FROM trading.position_states s
    WHERE s.paper_account_id = p_paper_account AND s.position_id = v_id
    ORDER BY s.seq DESC
    LIMIT 1;
    IF v_position.market IS DISTINCT FROM 'FUTURES' OR v_last.status IS DISTINCT FROM 'abierta'
    THEN
        RAISE EXCEPTION 'posicion_cerrada: % has no funding', v_id;
    END IF;
    -- C25: the first one due that is not booked; and no lot from its instant on, except those
    -- that its component settles before it
    IF v_time IS NULL OR v_time IS DISTINCT FROM (trading.funding_instants(
        v_position.symbol, v_last.funding_booked_through, v_time
    ))[1] OR EXISTS (
        SELECT 1
        FROM trading.lots l
        JOIN trading.sim_orders o ON o.order_id = l.order_id
        WHERE o.paper_account_id = p_paper_account AND o.position_id = v_id
          AND l.economic_at >= v_time
          AND NOT EXISTS (
              SELECT 1 FROM trading.component_events e
              WHERE e.component_id = p_component AND e.order_id = l.order_id
                AND e.trigger = l.trigger
          )
    ) THEN
        RAISE EXCEPTION 'orden_del_funding: % does not follow what is booked of %', v_time, v_id;
    END IF;
    -- its two inputs, as recorded, and when each is known
    IF v_rate ->> 'declared' IS NOT NULL THEN
        SELECT b.hasta INTO v_until FROM market.feed_batches b WHERE b.batch_id = p_batch;
        IF EXISTS (
            SELECT 1 FROM market.funding_rates r
            WHERE r.market = 'FUTURES' AND r.symbol = v_position.symbol AND r.kind = 'liquidado'
              AND r.funding_time = v_time AND r.recorded_at <= v_until
        ) THEN
            RAISE EXCEPTION 'tasa_conocida: the batch % has the rate of % in %', p_batch, v_time,
                v_position.symbol;
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM trading.declared_inputs d
            WHERE d.audit_id = v_rate ->> 'declared' AND d.position_id = v_id
              AND d.kind = 'tasa' AND d.moment = v_time
              AND d.value = (v_rate ->> 'value')::numeric
              AND d.recorded_at = (v_rate ->> 'available_at')::timestamptz
              AND d.recorded_at <= v_until
        ) THEN
            RAISE EXCEPTION 'insumo_ausente: the rate of % in % is not declared so by %', v_time,
                v_position.symbol, v_until;
        END IF;
    ELSIF NOT EXISTS (
        SELECT 1 FROM market.funding_rates r
        WHERE r.market = 'FUTURES' AND r.symbol = v_position.symbol AND r.kind = 'liquidado'
          AND r.funding_time = v_time AND r.rate = (v_rate ->> 'value')::numeric
          AND r.recorded_at = (v_rate ->> 'available_at')::timestamptz
    ) THEN
        RAISE EXCEPTION 'insumo_ausente: the rate of % in % is not the recorded one', v_time,
            v_position.symbol;
    END IF;
    IF v_mark ->> 'supposed' IS NOT NULL THEN
        v_supposed := trading.supposed_mark(
            v_position.symbol, v_time,
            v_position.direction * (v_rate ->> 'value')::numeric > 0, p_batch,
            (v_mark ->> 'passed_at')::timestamptz
        );
        IF (v_mark ->> 'value')::numeric IS DISTINCT FROM (v_supposed ->> 'value')::numeric
            OR (v_mark ->> 'available_at')::timestamptz
                IS DISTINCT FROM (v_supposed ->> 'available_at')::timestamptz
        THEN
            RAISE EXCEPTION 'supuesto: the mark of % in % is supposed %, and not %', v_time,
                v_position.symbol, v_supposed, v_mark;
        END IF;
    ELSIF NOT EXISTS (
        SELECT 1 FROM market.feed_marks m
        WHERE m.symbol = v_position.symbol
          AND m.recibido = (v_mark ->> 'available_at')::timestamptz
          AND m.value::numeric = (v_mark ->> 'value')::numeric
          AND div(m.kucoin_time::numeric, 1000) = extract(epoch FROM v_time)
    ) THEN
        RAISE EXCEPTION 'insumo_ausente: the mark of % in % is not the recorded one', v_time,
            v_position.symbol;
    END IF;
    v_done := trading.check_known(
        p_at, p_component, v_time, greatest(
            v_time, (v_rate ->> 'released_at')::timestamptz,
            (v_mark ->> 'released_at')::timestamptz
        ), v_confirmation, v_known
    );
    SELECT (e.request ->> 'multiplier')::numeric INTO v_multiplier
    FROM ledger.events e
    WHERE e.paper_account_id = p_paper_account AND e.position_id = v_id
      AND e.kind = 'margen_futures'
    LIMIT 1;
    v_amount := ceil(
        v_position.direction * (v_rate ->> 'value')::numeric * v_last.contracts * v_multiplier
        * (v_mark ->> 'value')::numeric * 1000000000000000000
    ) * 0.000000000000000001;
    IF v_amount IS NULL OR (v_amount = 0) <> (v_event IS NULL) OR (
        v_event IS NOT NULL AND (
            v_event ->> 'kind' IS DISTINCT FROM 'funding'
            OR (v_event -> 'request' ->> 'paid')::numeric IS DISTINCT FROM v_amount
            OR (v_event -> 'request' ->> 'at')::timestamptz IS DISTINCT FROM v_known
            OR v_event -> 'context' ->> 'position' IS DISTINCT FROM v_id
            OR v_event ->> 'dedupe_key' IS DISTINCT FROM
                v_id || ':funding:' || to_char(v_time, 'YYYYMMDD"T"HH24MISS"Z"')
        )
    ) THEN
        RAISE EXCEPTION 'importe: the funding % of % is %', v_time, v_id, v_amount;
    END IF;
    IF v_event IS NOT NULL THEN
        v_posted := ledger.post_event(p_paper_account, v_event);
        v_ids := ARRAY[v_posted ->> 'event_id'];
    END IF;
    INSERT INTO trading.funding_bookings (
        paper_account_id, position_id, funding_time, amount, event_id, rate, rate_available_at,
        rate_released_at, mark, mark_available_at, mark_released_at, supposed, declared,
        confirmation_us, known_at, request_sha256
    )
    VALUES (
        p_paper_account, v_id, v_time, v_amount, v_ids[1], (v_rate ->> 'value')::numeric,
        (v_rate ->> 'available_at')::timestamptz, (v_rate ->> 'released_at')::timestamptz,
        (v_mark ->> 'value')::numeric, (v_mark ->> 'available_at')::timestamptz,
        (v_mark ->> 'released_at')::timestamptz, v_mark ->> 'supposed', v_rate ->> 'declared',
        v_confirmation, v_known, trading.request_hash(p_request)
    );
    INSERT INTO trading.position_states (
        paper_account_id, position_id, seq, status, contracts, entry_notional, opening_value,
        funding_booked_through
    )
    VALUES (
        p_paper_account, v_id, v_last.seq + 1, v_last.status, v_last.contracts,
        v_last.entry_notional, v_last.opening_value, v_time
    );
    RETURN v_ids;
END
$$;
SET ROLE kbot_owner;
