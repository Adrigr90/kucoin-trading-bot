-- Phase 5, stage F5-E6a: what the processes keep (02 §7.7). Runs as kbot_owner, in the one
-- transaction of the migration, except the statements that give the functions to their owner
-- kbot_fn_owner (at the end).
--
-- The services call the functions of 0009. This migration adds what those functions and the
-- snapshot need to know of the processes: which session is calling, who is alive, whether the
-- lives of the account are all at the same batch, and how far all of them are supervised.
--
-- Two tables are updated in place, and only them: the last beat of a service and the last step
-- of a life. Neither is evidence: what decided anything with them keeps it in its own row.

-- The sessions of the services (§7.7.2): one per connection. after_evaluation is the last
-- evaluation of the account when it began, and after_beat the last beat of its watchdog: what
-- came before a session is told by their order and not by a clock, which a restart of the server
-- may set back.
CREATE TABLE ops.sessions (
    run_id text NOT NULL PRIMARY KEY CHECK (run_id <> ''),
    service text NOT NULL CHECK (service IN ('svc-risk', 'svc-broker', 'svc-watchdog')),
    paper_account_id int8 NOT NULL REFERENCES trading.paper_accounts (paper_account_id),
    backend_pid int4 NOT NULL,
    server_started_at timestamptz NOT NULL,
    after_evaluation int8 NOT NULL CHECK (after_evaluation >= 0),
    after_beat int8 NOT NULL CHECK (after_beat >= 0),
    started_at timestamptz NOT NULL
);

-- The last beat of each service of an account (§7.7.3). Its number never starts again.
CREATE TABLE ops.heartbeats (
    paper_account_id int8 NOT NULL REFERENCES trading.paper_accounts (paper_account_id),
    service text NOT NULL,
    run_id text NOT NULL REFERENCES ops.sessions (run_id),
    number int8 NOT NULL CHECK (number >= 1),
    beat_at timestamptz NOT NULL,
    state text NOT NULL CHECK (state <> ''),
    PRIMARY KEY (paper_account_id, service)
);

-- What the start of svc-risk found (§7.7.4): a row when it changes, until it is complete.
CREATE TABLE ops.startups (
    run_id text NOT NULL REFERENCES ops.sessions (run_id),
    seq int4 NOT NULL CHECK (seq >= 1),
    ready bool NOT NULL,
    checks text NOT NULL CHECK (checks <> ''),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, seq)
);

-- Whether the account is half settled (§7.7.1): some lives are up to date and others are not. A
-- row each time it changes. Without any row it is.
CREATE TABLE trading.account_rounds (
    paper_account_id int8 NOT NULL REFERENCES trading.paper_accounts (paper_account_id),
    seq int8 NOT NULL CHECK (seq >= 1),
    half_settled bool NOT NULL,
    cause text NOT NULL CHECK (cause IN ('sesion', 'evento', 'lote', 'ronda')),
    batch_id int8 REFERENCES market.feed_batches (batch_id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (paper_account_id, seq),
    CHECK (half_settled = (cause <> 'ronda')),
    CHECK (half_settled = (batch_id IS NULL))
);

-- The last step of each life (§7.7.5): up to which batch, and up to which instant everything of
-- it is settled. A step is one a second, so its row is updated; what a step decided is in its
-- evidence. settled is false from anything booked of the life until its next step.
CREATE TABLE trading.life_steps (
    reservation_id uuid NOT NULL PRIMARY KEY,
    paper_account_id int8 NOT NULL,
    position_id text NOT NULL,
    batch_id int8 NOT NULL REFERENCES market.feed_batches (batch_id),
    processed_until timestamptz,
    exhausted bool NOT NULL,
    settled bool NOT NULL,
    recorded_at timestamptz NOT NULL,
    UNIQUE (paper_account_id, position_id),
    FOREIGN KEY (paper_account_id, position_id, reservation_id)
        REFERENCES trading.risk_reservations (paper_account_id, position_id, reservation_id)
);

-- A crossing found behind the watermark (F5E6-06): what the watermark was, when it was written,
-- and up to where the supervision must go before an entry is admitted again.
CREATE TABLE trading.late_crossings (
    paper_account_id int8 NOT NULL,
    position_id text NOT NULL,
    name text NOT NULL CHECK (name <> ''),
    crossed_at timestamptz NOT NULL,
    watermark timestamptz NOT NULL CHECK (watermark >= crossed_at),
    written_at timestamptz NOT NULL,
    tau_exec_seconds int4 NOT NULL CHECK (tau_exec_seconds >= 0),
    target_at timestamptz NOT NULL CHECK (target_at >= written_at),
    PRIMARY KEY (paper_account_id, position_id, name),
    FOREIGN KEY (paper_account_id, position_id)
        REFERENCES trading.paper_positions (paper_account_id, position_id)
);

CREATE TRIGGER sessions_solo_insercion
    BEFORE UPDATE OR DELETE ON ops.sessions
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sessions_sin_vaciado
    BEFORE TRUNCATE ON ops.sessions
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER startups_solo_insercion
    BEFORE UPDATE OR DELETE ON ops.startups
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER startups_sin_vaciado
    BEFORE TRUNCATE ON ops.startups
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER account_rounds_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.account_rounds
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER account_rounds_sin_vaciado
    BEFORE TRUNCATE ON trading.account_rounds
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER late_crossings_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.late_crossings
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER late_crossings_sin_vaciado
    BEFORE TRUNCATE ON trading.late_crossings
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();

-- The service of the role that calls (as in trading.assert_class): nobody speaks for another.
-- Nobody executes it.
CREATE FUNCTION ops.calling_service() RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_role text := coalesce(nullif(current_setting('role'), 'none'), session_user::text);
    v_service text := CASE v_role
        WHEN 'kbot_risk' THEN 'svc-risk'
        WHEN 'kbot_broker' THEN 'svc-broker'
        WHEN 'kbot_watchdog' THEN 'svc-watchdog'
    END;
BEGIN
    IF v_service IS NULL THEN
        RAISE EXCEPTION 'servicio_ajeno: the role % is of no service', v_role;
    END IF;
    RETURN v_service;
END
$$;

-- The session of the connection that calls, of that service and that account, or an error: the
-- name that the connection carries can be written by anyone, and its row says of which backend it
-- is. Nobody executes it.
CREATE FUNCTION ops.assert_session(p_paper_account int8, p_service text) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_run text;
BEGIN
    SELECT s.run_id INTO v_run
    FROM ops.sessions s
    WHERE s.run_id = current_setting('kbot.session.' || replace(p_service, 'svc-', ''), true)
      AND s.service = p_service AND s.paper_account_id = p_paper_account
      AND s.backend_pid = pg_backend_pid()
      AND s.server_started_at = pg_postmaster_start_time();
    IF NOT FOUND THEN
        RAISE EXCEPTION 'sin_sesion: this connection is no session of % for the account %',
            p_service, p_paper_account;
    END IF;
    RETURN v_run;
END
$$;

-- Whether the account is half settled (§7.7.1): from the first thing booked of a round, or a new
-- session of the broker, until a round is complete. One that never had a complete round is.
CREATE FUNCTION trading.is_half_settled(p_paper_account int8) RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
BEGIN
    RETURN coalesce((
        SELECT r.half_settled
        FROM trading.account_rounds r
        WHERE r.paper_account_id = p_paper_account
        ORDER BY r.seq DESC
        LIMIT 1
    ), true);
END
$$;

-- The account is half settled from now on, if it was not already. Nobody executes it.
CREATE FUNCTION trading.open_round(p_paper_account int8, p_cause text) RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_seq int8;
    v_half bool;
BEGIN
    SELECT r.seq, r.half_settled INTO v_seq, v_half
    FROM trading.account_rounds r
    WHERE r.paper_account_id = p_paper_account
    ORDER BY r.seq DESC
    LIMIT 1;
    IF v_half THEN
        RETURN false;
    END IF;
    INSERT INTO trading.account_rounds (paper_account_id, seq, half_settled, cause)
    VALUES (p_paper_account, coalesce(v_seq, 0) + 1, true, p_cause);
    RETURN true;
END
$$;

-- A session of a service (§7.7.2), one connection at a time for each account: the lock is of the
-- session, so it goes with it. The one of svc-broker takes the account and leaves it half settled
-- before it can give any step (§7.7.1): nobody knows what the one before left undone.
CREATE FUNCTION ops.begin_session(p_paper_account int8, p_run text) RETURNS timestamptz
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_service text := ops.calling_service();
    v_at timestamptz;
    v_done bool;
    v_name text;
BEGIN
    IF NOT pg_try_advisory_lock(
        hashtextextended('kbot:' || v_service || ':' || p_paper_account, 0)
    ) THEN
        RAISE EXCEPTION 'otra_copia: % is already running for the account %', v_service,
            p_paper_account;
    END IF;
    IF v_service = 'svc-broker' THEN
        v_at := trading.lock_account(p_paper_account, 'broker');
        v_done := trading.open_round(p_paper_account, 'sesion');
    ELSE
        v_at := clock_timestamp();
    END IF;
    INSERT INTO ops.sessions (
        run_id, service, paper_account_id, backend_pid, server_started_at, after_evaluation,
        after_beat, started_at
    )
    VALUES (
        p_run, v_service, p_paper_account, pg_backend_pid(), pg_postmaster_start_time(),
        coalesce((
            SELECT max(e.seq) FROM trading.risk_evaluations e
            WHERE e.paper_account_id = p_paper_account
        ), 0),
        coalesce((
            SELECT h.number FROM ops.heartbeats h
            WHERE h.paper_account_id = p_paper_account AND h.service = 'svc-watchdog'
        ), 0),
        v_at
    );
    v_name := set_config('kbot.session.' || replace(v_service, 'svc-', ''), p_run, false);
    RETURN v_at;
END
$$;

-- A beat (§7.7.3): of the service that calls, in its session, at the instant of the base. It gives
-- its number.
CREATE FUNCTION ops.beat(p_paper_account int8, p_state text) RETURNS int8
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_service text := ops.calling_service();
    v_run text := ops.assert_session(p_paper_account, v_service);
    v_number int8;
BEGIN
    UPDATE ops.heartbeats h
    SET run_id = v_run, number = h.number + 1, beat_at = clock_timestamp(), state = p_state
    WHERE h.paper_account_id = p_paper_account AND h.service = v_service;
    IF NOT FOUND THEN
        INSERT INTO ops.heartbeats (paper_account_id, service, run_id, number, beat_at, state)
        VALUES (p_paper_account, v_service, v_run, 1, clock_timestamp(), p_state);
    END IF;
    SELECT h.number INTO v_number
    FROM ops.heartbeats h
    WHERE h.paper_account_id = p_paper_account AND h.service = v_service;
    RETURN v_number;
END
$$;

-- What the start of svc-risk finds (§7.7.4): a row when it changes, and none after the complete
-- one. Whether it wrote it.
CREATE FUNCTION ops.record_startup(p_paper_account int8, p_ready bool, p_checks text) RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_run text := ops.assert_session(p_paper_account, 'svc-risk');
    v_last ops.startups%ROWTYPE;
BEGIN
    SELECT * INTO v_last
    FROM ops.startups s
    WHERE s.run_id = v_run
    ORDER BY s.seq DESC
    LIMIT 1;
    IF v_last.ready IS NOT DISTINCT FROM p_ready AND v_last.checks = p_checks THEN
        RETURN false;
    END IF;
    IF v_last.ready THEN
        RAISE EXCEPTION 'arranque_completo: the start of % is already complete', v_run;
    END IF;
    INSERT INTO ops.startups (run_id, seq, ready, checks)
    VALUES (v_run, coalesce(v_last.seq, 0) + 1, p_ready, p_checks);
    RETURN true;
END
$$;

-- What a service has to tell the owner by itself (§7.7.4, §7.7.5): once for each key, whatever it
-- says later, also after another start. Whether it is new.
CREATE FUNCTION ops.raise_alert(p_paper_account int8, p_market text, p_symbol text, p_key text, p_payload text)
    RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = ops, trading, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_service text := ops.calling_service();
    v_run text := ops.assert_session(p_paper_account, v_service);
    v_key text := 'proceso:' || v_service || ':' || p_paper_account || ':' || p_key;
    v_alert uuid;
BEGIN
    IF p_key IS NULL OR p_key = '' OR jsonb_typeof(p_payload::jsonb) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'alerta: it needs its key and an object, not % and %', p_key, p_payload;
    END IF;
    IF EXISTS (SELECT 1 FROM ops.events e WHERE e.dedupe_key = v_key) THEN
        RETURN false;
    END IF;
    v_alert := ops.emit_event(
        p_paper_account, p_market, p_symbol, 'alerta', 'alertas', v_key, v_run, NULL, p_payload,
        false
    );
    RETURN true;
END
$$;

-- What is booked leaves the account half settled, in its own transaction (§7.7.1), whoever books
-- it; and the step of its life is no longer up to date. The cash that an entry reserves and gives
-- back is of no life yet: it books nothing that happened in the market.
CREATE FUNCTION trading.after_booking() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_position text;
    v_done bool;
BEGIN
    IF TG_TABLE_NAME = 'lots' THEN
        SELECT o.position_id INTO v_position
        FROM trading.sim_orders o
        WHERE o.order_id = NEW.order_id;
        v_done := trading.open_round(NEW.paper_account_id, 'lote');
    ELSIF NEW.kind NOT IN ('reserva', 'liberacion') THEN
        v_position := NEW.position_id;
        v_done := trading.open_round(NEW.paper_account_id, 'evento');
    END IF;
    UPDATE trading.life_steps s
    SET settled = false
    WHERE s.paper_account_id = NEW.paper_account_id AND s.position_id = v_position AND s.settled;
    RETURN NULL;
END
$$;

-- The step of a life (§7.7.5), in the transaction of what it books and after it: the batch that it
-- reached and up to where all of it is settled. One that ran out of its limit in what is settled
-- does not move the instant. It never goes back.
CREATE FUNCTION trading.record_step(
    p_paper_account int8, p_reservation uuid, p_batch int8, p_until timestamptz, p_exhausted bool
)
    RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_at timestamptz;
    v_position text;
    v_end timestamptz;
    v_last trading.life_steps%ROWTYPE;
    v_until timestamptz;
BEGIN
    v_at := trading.assert_lock(p_paper_account, ARRAY['broker']);
    SELECT r.position_id INTO v_position
    FROM trading.risk_reservations r
    JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
    WHERE r.reservation_id = p_reservation AND r.paper_account_id = p_paper_account
      AND NOT EXISTS (
          SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id
      );
    IF NOT FOUND THEN
        RAISE EXCEPTION 'sin_vida: % is no life of the account %', p_reservation,
            p_paper_account;
    END IF;
    SELECT b.hasta INTO v_end FROM market.feed_batches b WHERE b.batch_id = p_batch;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'lote: there is no batch %', p_batch;
    END IF;
    SELECT * INTO v_last FROM trading.life_steps s WHERE s.reservation_id = p_reservation;
    v_until := CASE WHEN p_exhausted THEN v_last.processed_until ELSE p_until END;
    IF p_batch < v_last.batch_id THEN
        RAISE EXCEPTION 'lote: % already reached the batch %, after %', p_reservation,
            v_last.batch_id, p_batch;
    END IF;
    IF v_until > v_end OR v_until < v_last.processed_until
        OR (v_until IS NULL AND v_last.processed_until IS NOT NULL)
    THEN
        RAISE EXCEPTION 'marca: % settled until %, after % and with a batch until %',
            p_reservation, v_until, v_last.processed_until, v_end;
    END IF;
    IF v_last.reservation_id IS NULL THEN
        INSERT INTO trading.life_steps (
            reservation_id, paper_account_id, position_id, batch_id, processed_until, exhausted,
            settled, recorded_at
        )
        VALUES (
            p_reservation, p_paper_account, v_position, p_batch, v_until, p_exhausted, true, v_at
        );
    ELSE
        UPDATE trading.life_steps s
        SET batch_id = p_batch, processed_until = v_until, exhausted = p_exhausted,
            settled = true, recorded_at = v_at
        WHERE s.reservation_id = p_reservation;
    END IF;
    RETURN true;
END
$$;

-- The crossing that is written behind the watermark (F5E6-06): the supervision had been declared
-- beyond it, so no entry is admitted until the watermark gets a whole deadline after its
-- discovery. The alert says whether there was an interval without protection, which only starts at
-- the end of the deadline of the crossing (F5E6-11), and which entries were admitted in it. Nobody
-- executes it.
CREATE FUNCTION trading.late_crossing(
    p_paper_account int8, p_at timestamptz, p_position text, p_name text, p_crossed timestamptz
)
    RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_format text := 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"';
    v_watermark timestamptz;
    v_tau int4;
    v_target timestamptz;
    v_since timestamptz;
    v_entries text[];
    v_market text;
    v_symbol text;
    v_correlation text;
    v_done bool;
    v_alert uuid;
BEGIN
    SELECT w.processed_until INTO v_watermark
    FROM trading.stop_watermarks w
    WHERE w.paper_account_id = p_paper_account
    ORDER BY w.seq DESC
    LIMIT 1;
    IF (p_crossed <= v_watermark) IS NOT TRUE THEN
        RETURN false;
    END IF;
    SELECT (s.body::jsonb ->> 'tau_exec_seconds')::int4 INTO v_tau
    FROM trading.parameter_sets s
    WHERE s.paper_account_id = p_paper_account
    ORDER BY s.seq DESC
    LIMIT 1;
    v_target := p_at + v_tau * interval '1 second';
    INSERT INTO trading.late_crossings (
        paper_account_id, position_id, name, crossed_at, watermark, written_at,
        tau_exec_seconds, target_at
    )
    VALUES (
        p_paper_account, p_position, p_name, p_crossed, v_watermark, p_at, v_tau, v_target
    );
    v_done := ops.write_halt(
        p_paper_account, 'cruce_tardio', true, 'cruce_tardio:' || p_position || ':' || p_name
    );
    v_since := p_crossed + v_tau * interval '1 second';
    IF v_since < p_at THEN
        SELECT coalesce(array_agg(i.intent_id ORDER BY i.intent_id COLLATE "C"), '{}')
        INTO v_entries
        FROM trading.intents i
        JOIN trading.risk_decisions d ON d.intent_id = i.intent_id AND d.consumable
        JOIN trading.risk_evaluations e ON e.evaluation_id = d.evaluation_id
        LEFT JOIN trading.consumptions c
            ON c.intent_id = i.intent_id AND c.outcome = 'consumida'
        WHERE i.paper_account_id = p_paper_account AND i.kind = 'entrada'
          AND (
              e.evaluated_at BETWEEN v_since AND p_at OR c.consumed_at BETWEEN v_since AND p_at
          );
    END IF;
    SELECT p.market, p.symbol, p.correlation_id INTO v_market, v_symbol, v_correlation
    FROM trading.paper_positions p
    WHERE p.paper_account_id = p_paper_account AND p.position_id = p_position;
    v_alert := ops.emit_event(
        p_paper_account, v_market, v_symbol, 'alerta', 'alertas',
        'cruce_tardio:' || p_position || ':' || p_name, v_correlation, NULL,
        '{"cruce":"' || to_char(p_crossed, v_format)
            || '","descubierto":"' || to_char(p_at, v_format)
            || '","gravedad":"critica","hasta":"' || to_char(v_target, v_format)
            || '","marca":"' || to_char(v_watermark, v_format)
            || '","motivo":"cruce_tardio","position_id":' || to_json(p_position)::text
            || ',"sin_proteccion":' || CASE WHEN v_since < p_at
                THEN '{"desde":"' || to_char(v_since, v_format) || '","entradas":'
                    || to_json(v_entries)::text || '}'
                ELSE 'null' END
            || ',"suceso":' || to_json(p_name)::text || '}',
        false
    );
    RETURN true;
END
$$;

-- How far the stops of the account are supervised (§7.7.5), declared once for all its lives: none
-- that is open, or has an order without its lot, may be behind. Nothing happens to a life before
-- it is consumed. With the round complete the account is no longer half settled: every life that is
-- not released reached this very batch without running out of its limit, and nothing was booked of
-- it after. A life in another batch leaves it as it is. It gives whether the round is complete.
CREATE FUNCTION trading.supervise(p_paper_account int8, p_batch int8, p_until timestamptz)
    RETURNS bool
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_at timestamptz;
    v_end timestamptz;
    v_position text;
    v_behind timestamptz;
    v_done bool;
    v_complete bool;
    v_seq int8;
    v_half bool;
BEGIN
    v_at := trading.assert_lock(p_paper_account, ARRAY['broker']);
    SELECT b.hasta INTO v_end FROM market.feed_batches b WHERE b.batch_id = p_batch;
    IF NOT FOUND OR p_until IS NULL OR p_until > v_end THEN
        RAISE EXCEPTION 'marca: % is not of the batch %, until %', p_until, p_batch, v_end;
    END IF;
    SELECT t.position_id, t.until INTO v_position, v_behind
    FROM (
        SELECT r.position_id, greatest(s.processed_until, c.consumed_at) AS until
        FROM trading.risk_reservations r
        JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
        LEFT JOIN trading.life_steps s ON s.reservation_id = r.reservation_id
        WHERE r.paper_account_id = p_paper_account AND (
            NOT EXISTS (
                SELECT 1 FROM trading.reservation_ends e
                WHERE e.reservation_id = r.reservation_id
            ) OR (
                SELECT p.status FROM trading.position_states p
                WHERE p.paper_account_id = r.paper_account_id AND p.position_id = r.position_id
                ORDER BY p.seq DESC
                LIMIT 1
            ) = 'abierta'
        )
    ) t
    WHERE t.until < p_until
    ORDER BY t.until
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'marca: % is supervised until %, not until %', v_position, v_behind,
            p_until;
    END IF;
    v_done := trading.advance_watermark(p_paper_account, p_until);
    IF p_until >= (
        SELECT max(l.target_at) FROM trading.late_crossings l
        WHERE l.paper_account_id = p_paper_account
    ) THEN
        v_done := ops.write_halt(p_paper_account, 'cruce_tardio', false, 'supervisada');
    END IF;
    v_complete := NOT EXISTS (
        SELECT 1
        FROM trading.risk_reservations r
        JOIN trading.consumptions c ON c.intent_id = r.intent_id AND c.outcome = 'consumida'
        LEFT JOIN trading.life_steps s ON s.reservation_id = r.reservation_id
        WHERE r.paper_account_id = p_paper_account
          AND NOT EXISTS (
              SELECT 1 FROM trading.life_releases l WHERE l.reservation_id = r.reservation_id
          )
          AND CASE
              WHEN s.reservation_id IS NOT NULL
                  THEN s.batch_id <> p_batch OR s.exhausted OR NOT s.settled
              -- born after the batch and without anything booked: nothing of it is behind
              ELSE c.consumed_at < v_end OR EXISTS (
                  SELECT 1 FROM trading.reservation_ends e
                  WHERE e.reservation_id = r.reservation_id
              )
          END
    );
    IF v_complete THEN
        SELECT r.seq, r.half_settled INTO v_seq, v_half
        FROM trading.account_rounds r
        WHERE r.paper_account_id = p_paper_account
        ORDER BY r.seq DESC
        LIMIT 1;
        IF v_half IS DISTINCT FROM false THEN
            INSERT INTO trading.account_rounds (
                paper_account_id, seq, half_settled, cause, batch_id
            )
            VALUES (p_paper_account, coalesce(v_seq, 0) + 1, false, 'ronda', p_batch);
        END IF;
    END IF;
    RETURN v_complete;
END
$$;

-- In the tables themselves and not in the functions that write them (§7.7.1): whoever books
-- something of a life, today or later, leaves the account half settled.
CREATE TRIGGER events_a_medias
    AFTER INSERT ON ledger.events
    FOR EACH ROW EXECUTE FUNCTION trading.after_booking();
CREATE TRIGGER lots_a_medias
    AFTER INSERT ON trading.lots
    FOR EACH ROW EXECUTE FUNCTION trading.after_booking();

REVOKE ALL ON FUNCTION ops.calling_service() FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.assert_session(int8, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.is_half_settled(int8) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.open_round(int8, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.begin_session(int8, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.beat(int8, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.record_startup(int8, bool, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION ops.raise_alert(int8, text, text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.after_booking() FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.record_step(int8, uuid, int8, timestamptz, bool) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.late_crossing(int8, timestamptz, text, text, timestamptz)
    FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.supervise(int8, int8, timestamptz) FROM PUBLIC;

-- kbot_fn_owner: exactly what the functions need.
GRANT SELECT, INSERT ON TABLE
    ops.sessions, ops.heartbeats, ops.startups, trading.account_rounds, trading.life_steps,
    trading.late_crossings
    TO kbot_fn_owner;
GRANT UPDATE (run_id, number, beat_at, state) ON TABLE ops.heartbeats TO kbot_fn_owner;
GRANT UPDATE (batch_id, processed_until, exhausted, settled, recorded_at)
    ON TABLE trading.life_steps TO kbot_fn_owner;

-- The services: EXECUTE, and SELECT on what they read. None writes a table.
GRANT USAGE ON SCHEMA ops TO kbot_broker;
GRANT EXECUTE ON FUNCTION ops.begin_session(int8, text) TO kbot_risk, kbot_broker, kbot_watchdog;
GRANT EXECUTE ON FUNCTION ops.beat(int8, text) TO kbot_risk, kbot_broker, kbot_watchdog;
GRANT EXECUTE ON FUNCTION trading.is_half_settled(int8) TO kbot_risk;
GRANT EXECUTE ON FUNCTION ops.record_startup(int8, bool, text) TO kbot_risk;
GRANT EXECUTE ON FUNCTION ops.raise_alert(int8, text, text, text, text)
    TO kbot_risk, kbot_broker, kbot_watchdog;
GRANT EXECUTE ON FUNCTION trading.record_step(int8, uuid, int8, timestamptz, bool)
    TO kbot_broker;
GRANT EXECUTE ON FUNCTION trading.supervise(int8, int8, timestamptz) TO kbot_broker;
GRANT SELECT ON TABLE
    ops.sessions, ops.heartbeats, trading.account_rounds, trading.life_steps,
    trading.late_crossings
    TO kbot_risk, kbot_broker;
GRANT SELECT ON TABLE ops.startups TO kbot_risk;

-- The statements that run as the administrator that applies the migrations (as in 0006).
RESET ROLE;
ALTER FUNCTION ops.calling_service() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION ops.assert_session(int8, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.is_half_settled(int8) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.open_round(int8, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION ops.begin_session(int8, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION ops.beat(int8, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION ops.record_startup(int8, bool, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION ops.raise_alert(int8, text, text, text, text) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.after_booking() OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.record_step(int8, uuid, int8, timestamptz, bool) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.late_crossing(int8, timestamptz, text, text, timestamptz)
    OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.supervise(int8, int8, timestamptz) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
