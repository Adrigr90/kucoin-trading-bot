-- Phase 5, stage F5-E2b: the results of the simulator in PostgreSQL (02 §7.2.9). Runs as
-- kbot_owner, in the one transaction of the migration, except the one statement that gives
-- the five functions to their owner kbot_fn_owner (at the end).
--
-- A result is the audited cycle of a position, or the residual portfolio of an asset
-- (F5E2-17). Each event of the ledger has one owner result (F5E2-15); the evidence is a
-- chain of revisions; the classifications are totally ordered by seq, never by the hour;
-- and a correction is booked, linked and classified in one transition (§7.2.8). Nothing is
-- ever updated or deleted.

-- The new kinds of the ledger (F5-E2a): the event cierre_polvo (with the entry
-- traspaso_polvo, which exists) and the event and template correccion.
ALTER TABLE ledger.events DROP CONSTRAINT events_kind_check;
ALTER TABLE ledger.events ADD CONSTRAINT events_kind_check CHECK (
    kind IN (
        'apertura', 'reserva', 'liberacion', 'compra_spot', 'venta_spot',
        'margen_futures', 'funding', 'cierre_futures', 'liquidacion', 'venta_polvo',
        'cierre_polvo', 'correccion'
    )
);
ALTER TABLE ledger.journal DROP CONSTRAINT journal_template_check;
ALTER TABLE ledger.journal ADD CONSTRAINT journal_template_check CHECK (
    template IN (
        'apertura', 'reserva', 'liberacion', 'compra_spot', 'venta_spot', 'comision',
        'margen_futures', 'funding', 'cierre_futures', 'cierre_con_deficit', 'liquidacion',
        'traspaso_polvo', 'venta_polvo', 'correccion'
    )
);

-- The difference of each result account between two branches, and what it costs from
-- cash_free, the rest to the deficit (§7.2.8). It never closes an account.
INSERT INTO ledger.template_rules (template, kind, label, sign, required, closes, qualifiers)
VALUES
    ('correccion', 'realized_pnl', 'posicion', '±', false, false, ''),
    ('correccion', 'fees', 'posicion', '±', false, false, ''),
    ('correccion', 'funding', 'posicion', '±', false, false, ''),
    ('correccion', 'liquidation_loss', 'posicion', '±', false, false, ''),
    ('correccion', 'cash_free', 'posicion', '-', false, false, ''),
    ('correccion', 'deficit_simulado', 'posicion', '-', false, false, '');

-- The results: one per position, one residual per asset (§7.2.9, F5E2-17). The caller gives
-- the UUID; the request is canonical (JCS) and its hash is the key of idempotency.
CREATE TABLE trading.sim_results (
    result_id uuid PRIMARY KEY,
    paper_account_id int8 NOT NULL REFERENCES trading.paper_accounts (paper_account_id),
    class text NOT NULL CHECK (class IN ('posicion', 'residual')),
    position_id text CHECK (position_id <> ''),
    asset text CHECK (asset <> ''),
    market text NOT NULL CHECK (market IN ('spot', 'futures')),
    request jsonb NOT NULL,
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((class = 'posicion') = (position_id IS NOT NULL)),
    CHECK ((class = 'residual') = (asset IS NOT NULL)),
    CHECK (class = 'posicion' OR market = 'spot'),
    UNIQUE (result_id, paper_account_id),
    UNIQUE (paper_account_id, position_id),
    UNIQUE (paper_account_id, asset)
);

-- The evidence: a chain of revisions, each with its canonical text (JCS, UTF-8), the hash of
-- its bytes, checked by trading.add_evidence, and the last disponible_en it contains.
-- Revision 1 has no previous one.
CREATE TABLE trading.sim_evidence (
    result_id uuid NOT NULL REFERENCES trading.sim_results (result_id),
    revision int4 NOT NULL CHECK (revision >= 1),
    previous int4,
    evidence text NOT NULL,
    evidence_sha256 text NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    available_until timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (result_id, revision),
    FOREIGN KEY (result_id, previous) REFERENCES trading.sim_evidence (result_id, revision),
    -- F5E2B-03: the predecessor is demanded, so a NULL never passes as true.
    CHECK ((revision = 1 AND previous IS NULL) OR (previous IS NOT NULL AND previous = revision - 1))
);

-- The owner of each event (F5E2-15): one result, so no effect is counted or corrected twice.
-- A correction carries the revision it applies, once per result.
CREATE TABLE trading.sim_result_events (
    result_id uuid NOT NULL,
    paper_account_id int8 NOT NULL,
    event_id text NOT NULL UNIQUE,
    revision int4 CHECK (revision >= 2),
    -- F5E2B-01: the whole request of the correction (event, base and classification).
    correction_sha256 text CHECK (correction_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((revision IS NULL) = (correction_sha256 IS NULL)),
    PRIMARY KEY (result_id, event_id),
    UNIQUE (result_id, revision),
    FOREIGN KEY (result_id, paper_account_id)
        REFERENCES trading.sim_results (result_id, paper_account_id),
    FOREIGN KEY (event_id, paper_account_id)
        REFERENCES ledger.events (event_id, paper_account_id),
    FOREIGN KEY (result_id, revision) REFERENCES trading.sim_evidence (result_id, revision)
);

-- The classifications: the total order is seq, consecutive per result, not the hour
-- (recorded_at is only informative). Each revision is classified once.
CREATE TABLE trading.sim_classifications (
    result_id uuid NOT NULL,
    seq int4 NOT NULL CHECK (seq >= 1),
    previous_seq int4,
    revision int4 NOT NULL,
    classification jsonb NOT NULL,
    f1 text NOT NULL CHECK (f1 IN ('cumple', 'parcial', 'falla', 'no_aplica')),
    f2v text NOT NULL CHECK (f2v IN ('cumple', 'parcial', 'falla', 'no_aplica')),
    f2m text NOT NULL CHECK (f2m IN ('cumple', 'parcial', 'falla', 'no_aplica')),
    f3 text NOT NULL CHECK (f3 IN ('cumple', 'parcial', 'falla', 'no_aplica')),
    state text NOT NULL CHECK (state IN ('final_modelo', 'acotada', 'no_verificable')),
    range_best numeric,
    range_worst numeric,
    branch_id text NOT NULL CHECK (branch_id <> ''),
    branch_res numeric NOT NULL,
    retained_state text NOT NULL
        CHECK (retained_state IN ('final_modelo', 'acotada', 'no_verificable')),
    retained_worst numeric,
    retained_branch_id text NOT NULL CHECK (retained_branch_id <> ''),
    retained_branch_res numeric NOT NULL,
    classifier_version text NOT NULL CHECK (classifier_version <> ''),
    recorded_by text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (result_id, seq),
    UNIQUE (result_id, revision),
    FOREIGN KEY (result_id, previous_seq) REFERENCES trading.sim_classifications (result_id, seq),
    FOREIGN KEY (result_id, revision) REFERENCES trading.sim_evidence (result_id, revision),
    CHECK ((seq = 1 AND previous_seq IS NULL) OR (previous_seq IS NOT NULL AND previous_seq = seq - 1)),
    CHECK ((range_best IS NULL) = (range_worst IS NULL)),
    CHECK (range_worst IS NULL OR range_worst <= range_best),
    CHECK (range_worst IS NULL OR branch_res = range_worst),
    CHECK (state <> 'acotada' OR range_best IS NOT NULL),
    -- F5E2B-05: only finite amounts (numeric admits NaN and the infinities; a NULL passes).
    CONSTRAINT sim_classifications_finitas CHECK (
        range_best NOT IN ('NaN', 'Infinity', '-Infinity') AND range_worst NOT IN ('NaN', 'Infinity', '-Infinity')
        AND branch_res NOT IN ('NaN', 'Infinity', '-Infinity') AND retained_worst NOT IN ('NaN', 'Infinity', '-Infinity')
        AND retained_branch_res NOT IN ('NaN', 'Infinity', '-Infinity')
    )
);

-- Insert-only (§7.2.9): UPDATE, DELETE and TRUNCATE fail, also for the owner of the tables.
CREATE TRIGGER sim_results_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.sim_results
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_results_sin_vaciado
    BEFORE TRUNCATE ON trading.sim_results
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_evidence_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.sim_evidence
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_evidence_sin_vaciado
    BEFORE TRUNCATE ON trading.sim_evidence
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_result_events_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.sim_result_events
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_result_events_sin_vaciado
    BEFORE TRUNCATE ON trading.sim_result_events
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_classifications_solo_insercion
    BEFORE UPDATE OR DELETE ON trading.sim_classifications
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER sim_classifications_sin_vaciado
    BEFORE TRUNCATE ON trading.sim_classifications
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();

-- The owner of an event is a result of its position (in a residual one, a venta_polvo of its
-- asset, without a position); a correction names in its request that result and that
-- revision, and only a correction carries a revision.
CREATE FUNCTION trading.check_result_event() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_result trading.sim_results%ROWTYPE;
    v_event ledger.events%ROWTYPE;
BEGIN
    SELECT * INTO v_result
    FROM trading.sim_results r
    WHERE r.result_id = NEW.result_id AND r.paper_account_id = NEW.paper_account_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading: no result % in the paper account %',
            NEW.result_id, NEW.paper_account_id;
    END IF;
    SELECT * INTO v_event
    FROM ledger.events e
    WHERE e.event_id = NEW.event_id AND e.paper_account_id = NEW.paper_account_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading: no event % in the paper account %',
            NEW.event_id, NEW.paper_account_id;
    END IF;
    IF v_result.class = 'posicion' THEN
        IF v_event.position_id IS DISTINCT FROM v_result.position_id THEN
            RAISE EXCEPTION 'trading: the event % is not of the position %',
                NEW.event_id, v_result.position_id;
        END IF;
    ELSIF v_event.kind <> 'venta_polvo' OR v_event.position_id IS NOT NULL
        OR v_event.asset IS DISTINCT FROM v_result.asset
    THEN
        RAISE EXCEPTION 'trading: the event % is not a venta_polvo of %',
            NEW.event_id, v_result.asset;
    END IF;
    IF v_event.kind = 'correccion' THEN
        IF NEW.revision IS NULL
            OR v_event.request ->> 'result' IS DISTINCT FROM NEW.result_id::text
            OR (v_event.request -> 'revision') IS DISTINCT FROM to_jsonb(NEW.revision)
        THEN
            RAISE EXCEPTION 'trading: the correction % is not of the result % and revision %',
                NEW.event_id, NEW.result_id, NEW.revision;
        END IF;
    ELSIF NEW.revision IS NOT NULL THEN
        RAISE EXCEPTION 'trading: only a correction carries a revision';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER sim_result_events_dueno
    BEFORE INSERT ON trading.sim_result_events
    FOR EACH ROW EXECUTE FUNCTION trading.check_result_event();

-- The result of a position, or the residual one of an asset, with its revision 1 to come
-- (§7.2.9). The same key with the same hash gives what exists; with another hash, or
-- another UUID for the same position or asset, conflicto_idempotencia.
CREATE FUNCTION trading.record_result(p_paper_account int8, p_result jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_locked int8;
    v_request jsonb;
    v_sha256 text;
    v_id uuid;
    v_existing trading.sim_results%ROWTYPE;
BEGIN
    IF p_paper_account IS NULL OR jsonb_typeof(p_result) IS DISTINCT FROM 'object'
        OR jsonb_typeof(p_result -> 'request') IS DISTINCT FROM 'object'
    THEN
        RAISE EXCEPTION 'trading.record_result: no paper account or a malformed request';
    END IF;
    -- F5E1B-01: only in READ COMMITTED; the first step of the order of §8.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'trading.record_result: only in READ COMMITTED';
    END IF;
    SELECT a.paper_account_id INTO v_locked
    FROM trading.paper_accounts a
    WHERE a.paper_account_id = p_paper_account
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.record_result: no paper account %', p_paper_account;
    END IF;
    v_request := p_result -> 'request';
    v_sha256 := p_result ->> 'request_sha256';
    v_id := (v_request ->> 'result_id')::uuid;

    SELECT * INTO v_existing FROM trading.sim_results r WHERE r.result_id = v_id;
    IF NOT FOUND THEN
        SELECT * INTO v_existing
        FROM trading.sim_results r
        WHERE r.paper_account_id = p_paper_account
          AND (r.position_id = v_request ->> 'position'
               OR (r.class = 'residual' AND r.asset = v_request ->> 'asset'));
    END IF;
    IF FOUND THEN
        IF v_existing.result_id <> v_id
            OR v_existing.paper_account_id <> p_paper_account
            OR v_existing.request_sha256 IS DISTINCT FROM v_sha256
        THEN
            RAISE EXCEPTION 'conflicto_idempotencia'
                USING DETAIL = format('the result %s is recorded with another request', v_id);
        END IF;
    ELSE
        INSERT INTO trading.sim_results (
            result_id, paper_account_id, class, position_id, asset, market, request,
            request_sha256
        )
        VALUES (
            v_id, p_paper_account, v_request ->> 'class', v_request ->> 'position',
            CASE WHEN v_request ->> 'class' = 'residual' THEN v_request ->> 'asset' END,
            v_request ->> 'market', v_request, v_sha256
        );
    END IF;
    RETURN jsonb_build_object('result_id', v_id, 'paper_account_id', p_paper_account);
END
$$;

-- The events of each transaction of the position, linked to its result in that same
-- transaction (F5E2-15). Linking again to the same result does nothing; to another, it is
-- rejected. A correction is linked only by trading.apply_correction.
CREATE FUNCTION trading.link_events(p_paper_account int8, p_result uuid, p_events text[])
    RETURNS int4
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_locked int8;
    v_found uuid;
    v_event text;
    v_owner uuid;
    v_kind text;
    v_linked int4 := 0;
BEGIN
    IF p_paper_account IS NULL OR p_result IS NULL OR p_events IS NULL
        OR array_position(p_events, NULL) IS NOT NULL
    THEN
        RAISE EXCEPTION 'trading.link_events: no paper account, no result or no events';
    END IF;
    -- F5E1B-01: only in READ COMMITTED; the first step of the order of §8.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'trading.link_events: only in READ COMMITTED';
    END IF;
    SELECT a.paper_account_id INTO v_locked
    FROM trading.paper_accounts a
    WHERE a.paper_account_id = p_paper_account
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.link_events: no paper account %', p_paper_account;
    END IF;
    SELECT r.result_id INTO v_found
    FROM trading.sim_results r
    WHERE r.result_id = p_result AND r.paper_account_id = p_paper_account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.link_events: no result % in the paper account %',
            p_result, p_paper_account;
    END IF;
    FOREACH v_event IN ARRAY p_events LOOP
        SELECT e.kind INTO v_kind
        FROM ledger.events e
        WHERE e.event_id = v_event AND e.paper_account_id = p_paper_account;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'trading.link_events: no event % in the paper account %',
                v_event, p_paper_account;
        END IF;
        IF v_kind = 'correccion' THEN
            RAISE EXCEPTION 'trading.link_events: a correction is linked with its transition';
        END IF;
        SELECT l.result_id INTO v_owner
        FROM trading.sim_result_events l
        WHERE l.event_id = v_event;
        IF FOUND THEN
            IF v_owner <> p_result THEN
                RAISE EXCEPTION 'trading.link_events: the event % belongs to the result %',
                    v_event, v_owner;
            END IF;
            CONTINUE;
        END IF;
        INSERT INTO trading.sim_result_events (result_id, paper_account_id, event_id)
        VALUES (p_result, p_paper_account, v_event);
        v_linked := v_linked + 1;
    END LOOP;
    RETURN v_linked;
END
$$;

-- The next revision of the evidence, with the hash of its bytes; the same revision with the
-- same hash gives what exists, with another, conflicto_idempotencia.
CREATE FUNCTION trading.add_evidence(
    p_paper_account int8,
    p_result uuid,
    p_revision int4,
    p_evidence text,
    p_evidence_sha256 text,
    p_available_until timestamptz
) RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_locked int8;
    v_found uuid;
    v_existing text;
    v_existing_until timestamptz;
    v_last int4;
    v_last_available timestamptz;
BEGIN
    IF p_paper_account IS NULL OR p_result IS NULL OR p_revision IS NULL
        OR p_evidence IS NULL OR p_evidence_sha256 IS NULL OR p_available_until IS NULL
    THEN
        RAISE EXCEPTION 'trading.add_evidence: a missing argument';
    END IF;
    -- F5E1B-01: only in READ COMMITTED; the first step of the order of §8.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'trading.add_evidence: only in READ COMMITTED';
    END IF;
    SELECT a.paper_account_id INTO v_locked
    FROM trading.paper_accounts a
    WHERE a.paper_account_id = p_paper_account
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.add_evidence: no paper account %', p_paper_account;
    END IF;
    SELECT r.result_id INTO v_found
    FROM trading.sim_results r
    WHERE r.result_id = p_result AND r.paper_account_id = p_paper_account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.add_evidence: no result % in the paper account %',
            p_result, p_paper_account;
    END IF;
    IF p_evidence_sha256 IS DISTINCT FROM encode(sha256(convert_to(p_evidence, 'UTF8')), 'hex')
    THEN
        RAISE EXCEPTION 'trading.add_evidence: the hash is not that of the bytes';
    END IF;
    SELECT v.evidence_sha256, v.available_until INTO v_existing, v_existing_until
    FROM trading.sim_evidence v
    WHERE v.result_id = p_result AND v.revision = p_revision;
    IF FOUND THEN
        -- F5E2B-02: the same bytes and the same horizon, or it is another request.
        IF v_existing <> p_evidence_sha256 OR v_existing_until <> p_available_until THEN
            RAISE EXCEPTION 'conflicto_idempotencia'
                USING DETAIL = format('the revision %s of %s has other evidence',
                    p_revision, p_result);
        END IF;
    ELSE
        SELECT v.revision, v.available_until INTO v_last, v_last_available
        FROM trading.sim_evidence v
        WHERE v.result_id = p_result
        ORDER BY v.revision DESC
        LIMIT 1;
        IF p_revision IS DISTINCT FROM coalesce(v_last, 0) + 1 THEN
            RAISE EXCEPTION 'trading.add_evidence: the revision % is not the next one (%)',
                p_revision, coalesce(v_last, 0) + 1;
        END IF;
        -- each revision contains the data of the previous one, and more
        IF p_available_until < v_last_available THEN
            RAISE EXCEPTION 'trading.add_evidence: the revision % ends before the previous one',
                p_revision;
        END IF;
        INSERT INTO trading.sim_evidence (
            result_id, revision, previous, evidence, evidence_sha256, available_until
        )
        VALUES (
            p_result, p_revision, nullif(p_revision - 1, 0), p_evidence, p_evidence_sha256,
            p_available_until
        );
    END IF;
    RETURN jsonb_build_object('result_id', p_result, 'revision', p_revision);
END
$$;

-- The classification of a revision (§7.2.7): the hash of that revision; the state the
-- criteria give with the precedence; acotada with its range, the settled branch the worst
-- one; and what is retained recomputed from the last classification, so it never improves.
-- The next seq. The same revision with the same classification gives what exists; with
-- another, conflicto_idempotencia.
CREATE FUNCTION trading.classify_result(
    p_paper_account int8,
    p_result uuid,
    p_revision int4,
    p_classification jsonb
) RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_locked int8;
    v_found uuid;
    v_found_revision int4;
    c jsonb := p_classification;
    v_prev trading.sim_classifications%ROWTYPE;
    v_has_prev bool;
    v_existing jsonb;
    v_seq int4;
    v_criteria text[];
    v_state text;
    v_best numeric;
    v_worst numeric;
    v_branch_res numeric;
    v_retained_state text;
    v_retained_worst numeric;
    v_retained_id text;
    v_retained_res numeric;
BEGIN
    IF p_paper_account IS NULL OR p_result IS NULL OR p_revision IS NULL
        OR jsonb_typeof(c) IS DISTINCT FROM 'object'
    THEN
        RAISE EXCEPTION 'trading.classify_result: a missing argument';
    END IF;
    -- F5E1B-01: only in READ COMMITTED; the first step of the order of §8.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'trading.classify_result: only in READ COMMITTED';
    END IF;
    SELECT a.paper_account_id INTO v_locked
    FROM trading.paper_accounts a
    WHERE a.paper_account_id = p_paper_account
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.classify_result: no paper account %', p_paper_account;
    END IF;
    SELECT r.result_id INTO v_found
    FROM trading.sim_results r
    WHERE r.result_id = p_result AND r.paper_account_id = p_paper_account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.classify_result: no result % in the paper account %',
            p_result, p_paper_account;
    END IF;
    SELECT k.classification, k.seq INTO v_existing, v_seq
    FROM trading.sim_classifications k
    WHERE k.result_id = p_result AND k.revision = p_revision;
    IF FOUND THEN
        IF v_existing <> c THEN
            RAISE EXCEPTION 'conflicto_idempotencia'
                USING DETAIL = format('the revision %s of %s is classified otherwise',
                    p_revision, p_result);
        END IF;
        RETURN jsonb_build_object('result_id', p_result, 'revision', p_revision, 'seq', v_seq);
    END IF;
    SELECT v.revision INTO v_found_revision
    FROM trading.sim_evidence v
    WHERE v.result_id = p_result AND v.revision = p_revision
      AND v.evidence_sha256 = c ->> 'evidence_sha256';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.classify_result: the revision % of % has another hash',
            p_revision, p_result;
    END IF;

    SELECT * INTO v_prev
    FROM trading.sim_classifications k
    WHERE k.result_id = p_result
    ORDER BY k.seq DESC
    LIMIT 1;
    v_has_prev := FOUND;
    IF v_has_prev AND p_revision <= v_prev.revision THEN
        RAISE EXCEPTION 'trading.classify_result: the revision % is not after %',
            p_revision, v_prev.revision;
    END IF;

    -- The precedence of §7.1 and §7.2.7.
    v_criteria := ARRAY[c ->> 'f1', c ->> 'f2v', c ->> 'f2m', c ->> 'f3'];
    v_state := CASE
        WHEN 'falla' = ANY (v_criteria) THEN 'no_verificable'
        WHEN 'parcial' = ANY (v_criteria) THEN 'acotada'
        ELSE 'final_modelo'
    END;
    IF c ->> 'state' IS DISTINCT FROM v_state THEN
        RAISE EXCEPTION 'trading.classify_result: the state is %, not %', v_state, c ->> 'state';
    END IF;
    IF jsonb_typeof(c -> 'range') = 'array' THEN
        -- F5E2B-04: NULL or a whole pair, each end an exact decimal as text.
        IF jsonb_array_length(c -> 'range') <> 2
            OR jsonb_typeof(c -> 'range' -> 0) IS DISTINCT FROM 'string'
            OR jsonb_typeof(c -> 'range' -> 1) IS DISTINCT FROM 'string'
        THEN
            RAISE EXCEPTION 'trading.classify_result: a malformed range';
        END IF;
        v_best := (c -> 'range' ->> 0)::numeric;
        v_worst := (c -> 'range' ->> 1)::numeric;
    ELSIF c -> 'range' IS DISTINCT FROM 'null'::jsonb THEN
        RAISE EXCEPTION 'trading.classify_result: a malformed range';
    END IF;
    v_branch_res := (c -> 'branch' ->> 'res')::numeric;
    -- F5E2B-05: every amount is finite; what is retained comes from them and the last row.
    IF v_branch_res IN ('NaN', 'Infinity', '-Infinity') OR v_best IN ('NaN', 'Infinity', '-Infinity') OR v_worst IN ('NaN', 'Infinity', '-Infinity') THEN
        RAISE EXCEPTION 'trading.classify_result: an amount that is not finite';
    END IF;

    -- What is retained (§7.2.7): the worst state, the worst extreme, and the settled branch
    -- changes only to a result equal or worse (F5E2A-05).
    IF NOT v_has_prev THEN
        v_retained_state := v_state;
        v_retained_worst := v_worst;
        v_retained_id := c -> 'branch' ->> 'id';
        v_retained_res := v_branch_res;
    ELSE
        -- the order of what is retained: final_modelo < acotada < no_verificable
        v_retained_state := CASE
            WHEN v_state = 'no_verificable' OR v_prev.retained_state = 'no_verificable'
                THEN 'no_verificable'
            WHEN v_state = 'acotada' OR v_prev.retained_state = 'acotada' THEN 'acotada'
            ELSE 'final_modelo'
        END;
        v_retained_worst := CASE
            WHEN v_worst IS NULL THEN v_prev.retained_worst
            WHEN v_prev.retained_worst IS NULL THEN v_worst
            ELSE least(v_prev.retained_worst, v_worst)
        END;
        IF v_branch_res <= v_prev.retained_branch_res THEN
            v_retained_id := c -> 'branch' ->> 'id';
            v_retained_res := v_branch_res;
        ELSE
            v_retained_id := v_prev.retained_branch_id;
            v_retained_res := v_prev.retained_branch_res;
        END IF;
    END IF;
    IF c ->> 'retained_state' IS DISTINCT FROM v_retained_state
        OR (c ->> 'retained_worst')::numeric IS DISTINCT FROM v_retained_worst
        OR c -> 'retained_branch' ->> 'id' IS DISTINCT FROM v_retained_id
        OR (c -> 'retained_branch' ->> 'res')::numeric IS DISTINCT FROM v_retained_res
    THEN
        RAISE EXCEPTION 'trading.classify_result: what is retained improves or is not the last'
            USING DETAIL = format('expected %s, %s, %s %s', v_retained_state,
                v_retained_worst, v_retained_id, v_retained_res);
    END IF;

    v_seq := CASE WHEN v_has_prev THEN v_prev.seq + 1 ELSE 1 END;
    INSERT INTO trading.sim_classifications (
        result_id, seq, previous_seq, revision, classification, f1, f2v, f2m, f3, state,
        range_best, range_worst, branch_id, branch_res, retained_state, retained_worst,
        retained_branch_id, retained_branch_res, classifier_version, recorded_by
    )
    VALUES (
        p_result, v_seq, nullif(v_seq - 1, 0), p_revision, c, c ->> 'f1', c ->> 'f2v',
        c ->> 'f2m', c ->> 'f3', v_state, v_best, v_worst, c -> 'branch' ->> 'id',
        v_branch_res, v_retained_state, v_retained_worst, v_retained_id, v_retained_res,
        c ->> 'classifier_version', session_user
    );
    RETURN jsonb_build_object('result_id', p_result, 'revision', p_revision, 'seq', v_seq);
END
$$;

-- The transition of §7.2.8, all or nothing: under the lock of the paper account, the
-- identity and the base; the event correccion through ledger.post_event; its request names
-- this result and this revision; its link; and its classification (none while the position
-- is still provisional). The same revision with the same request gives what exists.
CREATE FUNCTION trading.apply_correction(
    p_paper_account int8,
    p_result uuid,
    p_revision int4,
    p_base int4,
    p_event jsonb,
    p_classification jsonb
) RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = trading, ledger, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_locked int8;
    v_classified jsonb;
    v_result trading.sim_results%ROWTYPE;
    v_existing text;
    v_existing_sha256 text;
    v_base int4;
    v_booked jsonb;
    v_event_id text;
    v_request text;
    v_seq int4;
BEGIN
    IF p_paper_account IS NULL OR p_result IS NULL OR p_revision IS NULL OR p_base IS NULL
        OR jsonb_typeof(p_event) IS DISTINCT FROM 'object'
    THEN
        RAISE EXCEPTION 'trading.apply_correction: a missing argument';
    END IF;
    -- F5E1B-01: only in READ COMMITTED; the first step of the order of §8.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'trading.apply_correction: only in READ COMMITTED';
    END IF;
    SELECT a.paper_account_id INTO v_locked
    FROM trading.paper_accounts a
    WHERE a.paper_account_id = p_paper_account
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'trading.apply_correction: no paper account %', p_paper_account;
    END IF;
    SELECT * INTO v_result
    FROM trading.sim_results r
    WHERE r.result_id = p_result AND r.paper_account_id = p_paper_account;
    IF NOT FOUND OR v_result.class <> 'posicion' THEN
        RAISE EXCEPTION 'trading.apply_correction: no result of a position % in %',
            p_result, p_paper_account;
    END IF;

    -- The retry (F5E2B-01): the whole request (the event by its request_sha256, as the ledger
    -- identifies it, the base and the classification, NULL included) identifies the
    -- transition; the same one gives the original answer, also after later corrections; any
    -- other, conflicto_idempotencia.
    v_request := encode(sha256(convert_to(jsonb_build_object(
        'event', p_event ->> 'request_sha256', 'base', p_base,
        'classification', p_classification
    )::text, 'UTF8')), 'hex');
    SELECT l.event_id, l.correction_sha256 INTO v_existing, v_existing_sha256
    FROM trading.sim_result_events l
    WHERE l.result_id = p_result AND l.revision = p_revision;
    IF FOUND THEN
        IF v_existing_sha256 IS DISTINCT FROM v_request THEN
            RAISE EXCEPTION 'conflicto_idempotencia'
                USING DETAIL = format('the revision %s of %s is corrected otherwise',
                    p_revision, p_result);
        END IF;
        -- Each revision is classified once: with a classification in the request, it is
        -- the one this correction made.
        IF p_classification IS NOT NULL THEN
            SELECT k.seq INTO v_seq
            FROM trading.sim_classifications k
            WHERE k.result_id = p_result AND k.revision = p_revision;
        END IF;
        RETURN jsonb_build_object('result_id', p_result, 'revision', p_revision,
            'event_id', v_existing, 'seq', v_seq);
    END IF;

    -- The base: the revision of the last correction applied, or that of the record (1).
    SELECT coalesce(max(l.revision), 1) INTO v_base
    FROM trading.sim_result_events l
    WHERE l.result_id = p_result;
    IF p_base <> v_base OR p_revision <= p_base THEN
        RAISE EXCEPTION 'trading.apply_correction: the base % is not % or the revision % is not after it',
            p_base, v_base, p_revision;
    END IF;
    IF p_event ->> 'kind' IS DISTINCT FROM 'correccion'
        OR p_event -> 'request' ->> 'result' IS DISTINCT FROM p_result::text
        OR (p_event -> 'request' -> 'revision') IS DISTINCT FROM to_jsonb(p_revision)
        OR (p_event -> 'request' -> 'base') IS DISTINCT FROM to_jsonb(p_base)
        OR p_event -> 'context' ->> 'position' IS DISTINCT FROM v_result.position_id
    THEN
        RAISE EXCEPTION 'trading.apply_correction: the event is not the correction of % at %',
            p_result, p_revision;
    END IF;

    v_booked := ledger.post_event(p_paper_account, p_event);
    v_event_id := v_booked ->> 'event_id';
    INSERT INTO trading.sim_result_events (
        result_id, paper_account_id, event_id, revision, correction_sha256
    )
    VALUES (p_result, p_paper_account, v_event_id, p_revision, v_request);
    IF p_classification IS NOT NULL THEN
        v_classified := trading.classify_result(
            p_paper_account, p_result, p_revision, p_classification
        );
    END IF;
    RETURN jsonb_build_object('result_id', p_result, 'revision', p_revision,
        'event_id', v_event_id, 'seq', v_classified -> 'seq');
END
$$;

REVOKE ALL ON FUNCTION trading.check_result_event() FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.record_result(int8, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.link_events(int8, uuid, text[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.add_evidence(int8, uuid, int4, text, text, timestamptz)
    FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.classify_result(int8, uuid, int4, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION trading.apply_correction(int8, uuid, int4, int4, jsonb, jsonb)
    FROM PUBLIC;

-- svc-broker says what is known of a result, what it is worth and its corrections (§7.5.18).
-- Here, because after their change of owner only the administrator could grant them. The other
-- two are called by the functions of 0009.
GRANT EXECUTE ON FUNCTION trading.add_evidence(int8, uuid, int4, text, text, timestamptz)
    TO kbot_broker;
GRANT EXECUTE ON FUNCTION trading.classify_result(int8, uuid, int4, jsonb) TO kbot_broker;
GRANT EXECUTE ON FUNCTION trading.apply_correction(int8, uuid, int4, int4, jsonb, jsonb)
    TO kbot_broker;

-- kbot_fn_owner: exactly what the five functions need.
GRANT SELECT, INSERT ON TABLE
    trading.sim_results, trading.sim_evidence, trading.sim_result_events,
    trading.sim_classifications
    TO kbot_fn_owner;

-- The statements that run as the administrator that applies the migrations (as in 0006):
-- only it can give a function to kbot_fn_owner, each one between RESET ROLE and SET ROLE.
RESET ROLE;
ALTER FUNCTION trading.record_result(int8, jsonb) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.link_events(int8, uuid, text[]) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.add_evidence(int8, uuid, int4, text, text, timestamptz)
    OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.classify_result(int8, uuid, int4, jsonb) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION trading.apply_correction(int8, uuid, int4, int4, jsonb, jsonb)
    OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
