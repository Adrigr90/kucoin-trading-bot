-- Phase 5, stage F5-E3b: the feed of the simulator in PostgreSQL (02 §7.3). Runs as
-- kbot_owner, in the one transaction of the migration, except the statements that give the
-- three functions of the interest and the holds to their owner kbot_fn_owner (at the end).
--
-- The recorder (kbot_ingest) writes each second one batch: one transaction with its rows and,
-- last, its row in feed_batches, which names the previous one (§7.3.4). The rows of a batch
-- can only be written in that transaction, and at its row the counts and the bound are
-- checked. The four volume tables are partitioned by UTC day and pruned by feed_drop_day,
-- never a day still held by an open life (§7.3.7); the control tables are never pruned.
-- Nothing is ever updated or deleted.

-- The batches (§7.3.4): a chain without jumps. Its row comes last in its transaction.
CREATE TABLE market.feed_batches (
    batch_id int8 NOT NULL PRIMARY KEY CHECK (batch_id >= 1),
    previous int8 UNIQUE REFERENCES market.feed_batches (batch_id),
    hasta timestamptz NOT NULL,
    lost_from timestamptz,
    lost_to timestamptz,
    trades int4 NOT NULL CHECK (trades >= 0),
    marks int4 NOT NULL CHECK (marks >= 0),
    books int4 NOT NULL CHECK (books >= 0),
    proofs int4 NOT NULL CHECK (proofs >= 0),
    disconnections int4 NOT NULL CHECK (disconnections >= 0),
    coverage int4 NOT NULL CHECK (coverage >= 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((previous IS NULL) = (batch_id = 1)),
    CHECK (previous IS NULL OR previous = batch_id - 1),
    CHECK (date_trunc('second', hasta AT TIME ZONE 'UTC') = hasta AT TIME ZONE 'UTC'),
    CHECK ((lost_from IS NULL) = (lost_to IS NULL)),
    CHECK (lost_from < lost_to AND lost_to <= hasta)
);

-- The trades of the covered instruments, all of them, in the text of KuCoin (§7.3.2).
CREATE TABLE market.feed_trades (
    recibido timestamptz NOT NULL,
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    symbol text NOT NULL,
    -- whole numbers as their digits, without leading zeros: one text per number, so a sequence
    -- is found by its text (F5E3C2-15); a time of at most 30 digits, a number for adelantada
    kucoin_time text NOT NULL CHECK (kucoin_time ~ '^(0|[1-9][0-9]{0,29})$'),
    sequence text NOT NULL CHECK (sequence ~ '^(0|[1-9][0-9]*)$'),
    price text NOT NULL CHECK (price ~ '^[0-9]'),
    size text NOT NULL CHECK (size ~ '^[0-9]'),
    side text NOT NULL CHECK (side IN ('buy', 'sell')),
    orden int2 NOT NULL DEFAULT 0 CHECK (orden >= 0),  -- its place among the rows of its key of one reading
    -- KuCoin's M more than 5 minutes (contraste.VENTANA) after the reading: the only rows of a
    -- minute received before the window by which the check reads them (F5E3C2-14)
    adelantada boolean NOT NULL GENERATED ALWAYS AS (
        kucoin_time::numeric
        > (extract(epoch FROM recibido - timestamptz '1970-01-01 00:00:00+00') + 300) * 1000000000
    ) STORED,
    PRIMARY KEY (market, symbol, sequence, recibido, orden)
) PARTITION BY RANGE (recibido);

-- Every value of the mark-price channel of a covered instrument (Futures).
CREATE TABLE market.feed_marks (
    recibido timestamptz NOT NULL,
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    symbol text NOT NULL,
    kucoin_time text NOT NULL CHECK (kucoin_time ~ '^(0|[1-9][0-9]*)$'),
    value text NOT NULL CHECK (value ~ '^[0-9]'),
    orden int2 NOT NULL DEFAULT 0 CHECK (orden >= 0),  -- its place among the rows of its key of one reading
    PRIMARY KEY (symbol, kucoin_time, recibido, orden)
) PARTITION BY RANGE (recibido);

-- Each invalid book, without its levels, and the last valid one of each second of recibido,
-- by instrument and depth (F5E3-01). A valid book has its sequence C, its publication P and
-- its levels; an invalid one, its reason (and C and P if it had them).
CREATE TABLE market.feed_books (
    segundo timestamptz NOT NULL,
    recibido timestamptz NOT NULL,
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    symbol text NOT NULL,
    depth int2 NOT NULL CHECK (depth IN (5, 50)),
    valid bool NOT NULL,
    sequence int8 CHECK (sequence >= 0),
    published_at timestamptz,
    bids jsonb,
    asks jsonb,
    reason text,
    orden int2 NOT NULL DEFAULT 0 CHECK (orden >= 0),  -- its place among the rows of its key of one reading
    PRIMARY KEY (market, symbol, depth, segundo, recibido, orden),
    CHECK (
        date_trunc('second', recibido AT TIME ZONE 'UTC') = segundo AT TIME ZONE 'UTC'
    ),
    CHECK (
        (valid AND sequence IS NOT NULL AND published_at IS NOT NULL AND bids IS NOT NULL
            AND asks IS NOT NULL AND reason IS NULL)
        OR (NOT valid AND bids IS NULL AND asks IS NULL AND reason IS NOT NULL)
    )
) PARTITION BY RANGE (segundo);

CREATE UNIQUE INDEX feed_books_un_valido_por_segundo
    ON market.feed_books (market, symbol, depth, segundo) WHERE valid;

-- The proofs of life of each connection (one per market): the last reception of each second.
CREATE TABLE market.feed_proofs (
    segundo timestamptz NOT NULL,
    recibido timestamptz NOT NULL,
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    PRIMARY KEY (market, segundo),
    CHECK (
        date_trunc('second', recibido AT TIME ZONE 'UTC') = segundo AT TIME ZONE 'UTC'
    )
) PARTITION BY RANGE (segundo);

-- The batch of each row, for the counts of its batch and for the reader of a replay.
CREATE INDEX feed_trades_lote ON market.feed_trades (batch_id);
-- the trades read before the window of their minute (F5E3C2-14): almost never any
CREATE INDEX feed_trades_adelantadas ON market.feed_trades (market, symbol) WHERE adelantada;
CREATE INDEX feed_marks_lote ON market.feed_marks (batch_id);
CREATE INDEX feed_books_lote ON market.feed_books (batch_id);
CREATE INDEX feed_proofs_lote ON market.feed_proofs (batch_id);

-- The known disconnections of a connection: its start (the last proof of life, as in §3.8),
-- its detection (its disponible_en, the recibido of the detection) and its cause.
CREATE TABLE market.feed_disconnections (
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    started_at timestamptz NOT NULL,
    recibido timestamptz NOT NULL,
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    cause text NOT NULL CHECK (cause IN (
        'desconexion', 'rotacion_planificada', 'sin_pong', 'suscripcion_rechazada',
        'proceso_detenido', 'mensaje_invalido'
    )),
    PRIMARY KEY (market, started_at),
    CHECK (recibido >= started_at)
);

CREATE INDEX feed_disconnections_lote ON market.feed_disconnections (batch_id);

-- The interest (§7.3.3): an alta and its baja for each owner of a need. An instrument is
-- interesting while it has an alta without its baja. Written only by feed_interest_set.
CREATE TABLE market.feed_interest (
    interest_id int8 GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    symbol text NOT NULL,
    reason text NOT NULL CHECK (reason IN ('senal', 'intencion', 'posicion', 'orden', 'reserva')),
    owner text NOT NULL CHECK (owner <> ''),
    kind text NOT NULL CHECK (kind IN ('alta', 'baja')),
    alta int8 REFERENCES market.feed_interest (interest_id),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (alta),
    CHECK ((kind = 'baja') = (alta IS NOT NULL))
);

-- The coverage (§7.3.3): the answer to each alta, open from its first ring row or impossible
-- with its cause, and its close at the mark of the batch that lowers the interest. Written
-- by the recorder in its batches.
CREATE TABLE market.feed_coverage (
    batch_id int8 NOT NULL
        REFERENCES market.feed_batches (batch_id) DEFERRABLE INITIALLY DEFERRED,
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    symbol text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('abierta', 'imposible', 'cerrada')),
    interest_id int8 NOT NULL REFERENCES market.feed_interest (interest_id),
    desde timestamptz,
    hasta timestamptz,
    cause text CHECK (cause IN ('grabador_parado', 'sin_datos_validos')),
    -- abierta only: whether it promises depth 50, its instrument's when it opens (F5E3C2-01)
    l50 boolean,
    PRIMARY KEY (interest_id, kind),
    CHECK ((kind = 'abierta') = (l50 IS NOT NULL)),
    CHECK (
        (kind = 'abierta' AND desde IS NOT NULL AND hasta IS NULL AND cause IS NULL)
        OR (kind = 'imposible' AND desde IS NULL AND hasta IS NULL AND cause IS NOT NULL)
        OR (kind = 'cerrada' AND desde IS NULL AND hasta IS NOT NULL AND cause IS NULL)
    )
);

CREATE INDEX feed_coverage_lote ON market.feed_coverage (batch_id);
-- The first batch whose mark is not before a moment (the cut of a check): the marks never go
-- back from one batch to the next, so it is the first by mark and batch_id.
CREATE INDEX feed_batches_marca ON market.feed_batches (hasta, batch_id);

-- The holds (§7.3.7): an open life keeps its feed from its desde on. Written only by
-- feed_hold_open and feed_hold_close.
CREATE TABLE market.feed_holds (
    hold_id uuid NOT NULL,
    kind text NOT NULL CHECK (kind IN ('abierta', 'cerrada')),
    interest_id int8 REFERENCES market.feed_interest (interest_id),
    desde timestamptz,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (hold_id, kind),
    CHECK (
        (kind = 'abierta' AND interest_id IS NOT NULL AND desde IS NOT NULL)
        OR (kind = 'cerrada' AND interest_id IS NULL AND desde IS NULL)
    )
);

-- Insert-only: UPDATE, DELETE and TRUNCATE fail, also for the owner of the tables. A volume
-- table loses a whole day only by detaching its partitions (feed_drop_day).
CREATE TRIGGER feed_batches_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_batches
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_batches_sin_vaciado
    BEFORE TRUNCATE ON market.feed_batches
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_trades_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_trades
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_trades_sin_vaciado
    BEFORE TRUNCATE ON market.feed_trades
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_marks_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_marks
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_marks_sin_vaciado
    BEFORE TRUNCATE ON market.feed_marks
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_books_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_books
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_books_sin_vaciado
    BEFORE TRUNCATE ON market.feed_books
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_proofs_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_proofs
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_proofs_sin_vaciado
    BEFORE TRUNCATE ON market.feed_proofs
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_disconnections_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_disconnections
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_disconnections_sin_vaciado
    BEFORE TRUNCATE ON market.feed_disconnections
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_interest_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_interest
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_interest_sin_vaciado
    BEFORE TRUNCATE ON market.feed_interest
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_coverage_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_coverage
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_coverage_sin_vaciado
    BEFORE TRUNCATE ON market.feed_coverage
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_holds_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_holds
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_holds_sin_vaciado
    BEFORE TRUNCATE ON market.feed_holds
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();

-- A row of a batch is written in the transaction of its batch, before its row: once the row of
-- the batch exists, nothing more enters it (§7.3.4, a batch never covers what is missing).
-- Every writer of the feed takes the lock 9313 at its first row or at the row of its batch,
-- and keeps it to its end, in READ COMMITTED: a transaction with rows of a batch not yet
-- committed excludes the one that would publish it, which then reads what the first left
-- (F5E3B-01). Rows of a batch that never commits are refused by its deferred key.
CREATE FUNCTION market.check_feed_row() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: the feed runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9313);
    IF EXISTS (SELECT 1 FROM market.feed_batches b WHERE b.batch_id = NEW.batch_id) THEN
        RAISE EXCEPTION 'market: the batch % is already written', NEW.batch_id;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER feed_trades_lote_abierto
    BEFORE INSERT ON market.feed_trades
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();
CREATE TRIGGER feed_marks_lote_abierto
    BEFORE INSERT ON market.feed_marks
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();
CREATE TRIGGER feed_books_lote_abierto
    BEFORE INSERT ON market.feed_books
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();
CREATE TRIGGER feed_proofs_lote_abierto
    BEFORE INSERT ON market.feed_proofs
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();
CREATE TRIGGER feed_disconnections_lote_abierto
    BEFORE INSERT ON market.feed_disconnections
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();
CREATE TRIGGER feed_coverage_lote_abierto
    BEFORE INSERT ON market.feed_coverage
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_row();

-- Each alta has one answer (§7.3.3): open or impossible, never both, of its own instrument; the
-- coverage closes only an open answer of an alta already lowered. The lock 9313 serializes
-- the writers, and a unique index over the answers excludes a second one in any case
-- (F5E3B-04).
CREATE FUNCTION market.check_feed_coverage() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: the feed runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9313);
    IF NOT EXISTS (
        SELECT 1 FROM market.feed_interest a
        WHERE a.interest_id = NEW.interest_id AND a.kind = 'alta'
          AND a.market = NEW.market AND a.symbol = NEW.symbol
    ) THEN
        RAISE EXCEPTION 'market: the coverage of % is not of an alta of its instrument',
            NEW.interest_id;
    END IF;
    IF NEW.kind IN ('abierta', 'imposible') AND EXISTS (
        SELECT 1 FROM market.feed_coverage c
        WHERE c.interest_id = NEW.interest_id AND c.kind IN ('abierta', 'imposible')
    ) THEN
        RAISE EXCEPTION 'market: the alta % already has its answer', NEW.interest_id;
    END IF;
    IF NEW.kind = 'cerrada' AND NOT (
        EXISTS (
            SELECT 1 FROM market.feed_coverage c
            WHERE c.interest_id = NEW.interest_id AND c.kind = 'abierta'
        ) AND EXISTS (SELECT 1 FROM market.feed_interest b WHERE b.alta = NEW.interest_id)
    ) THEN
        RAISE EXCEPTION 'market: the coverage of % closes without being open and lowered',
            NEW.interest_id;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER feed_coverage_respuesta
    BEFORE INSERT ON market.feed_coverage
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_coverage();

CREATE UNIQUE INDEX feed_coverage_una_respuesta ON market.feed_coverage (interest_id)
    WHERE kind IN ('abierta', 'imposible');

-- The check of a covered minute against its REST candle (F5E3C2-02, 10 to 12; 02 §7.3.13):
-- one row a minute, only inserted and never pruned, a control table in the hot copy. It keeps
-- the candle as it was, with no foreign key to its partition, which E4c-4b retires; its
-- trigger reads the candle and the cut again, so what it says comes from the base.
CREATE TABLE market.feed_rest_checks (
    market text NOT NULL CHECK (market IN ('SPOT', 'FUTURES')),
    symbol text NOT NULL,
    minute timestamptz NOT NULL CHECK (date_trunc('minute', minute) = minute),
    candle_recorded_at timestamptz NOT NULL,
    candle_open numeric NOT NULL,
    candle_high numeric NOT NULL,
    candle_low numeric NOT NULL,
    candle_close numeric NOT NULL,
    candle_volume numeric NOT NULL CHECK (candle_volume >= 0),
    corte_vela int8 NOT NULL REFERENCES market.feed_batches (batch_id),
    corte_cobertura int8 NOT NULL REFERENCES market.feed_batches (batch_id),
    corte_sha256 text NOT NULL CHECK (corte_sha256 ~ '^[0-9a-f]{64}$'),
    trades int4 NOT NULL CHECK (trades >= 0),
    feed_open numeric,
    feed_high numeric,
    feed_low numeric,
    feed_close numeric,
    feed_volume numeric NOT NULL CHECK (feed_volume >= 0),
    resultado text NOT NULL CHECK (resultado IN ('compatible', 'discrepa')),
    -- its reasons in this order, separated by commas; none when compatible
    motivos text NOT NULL CHECK (motivos = '' OR motivos ~ (
        '^(contradictoria|rest_sin_feed|feed_sin_rest|apertura|maximo|minimo|cierre|volumen)'
        '(,(rest_sin_feed|feed_sin_rest|apertura|maximo|minimo|cierre|volumen))*$'
    )),
    conocido timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (market, symbol, minute),
    CHECK ((resultado = 'compatible') = (motivos = '')),
    CHECK ((trades = 0) = (feed_open IS NULL)),
    CHECK (
        (feed_open IS NULL) = (feed_high IS NULL)
        AND (feed_open IS NULL) = (feed_low IS NULL)
        AND (feed_open IS NULL) = (feed_close IS NULL)
    )
);
CREATE TRIGGER feed_rest_checks_solo_insercion
    BEFORE UPDATE OR DELETE ON market.feed_rest_checks
    FOR EACH ROW EXECUTE FUNCTION ledger.forbid_change();
CREATE TRIGGER feed_rest_checks_sin_vaciado
    BEFORE TRUNCATE ON market.feed_rest_checks
    FOR EACH STATEMENT EXECUTE FUNCTION ledger.forbid_change();

-- A check is of the REST candle of last of its minute, as the base holds it, and of the cut
-- the base gives: the lowest batch whose mark is not before the candle's recorded_at, and the
-- lowest batch with an abierta of the instrument from the minute or before that no cerrada
-- ends before the minute does; the hash is that of the higher of the two.
CREATE FUNCTION market.check_feed_rest_check() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_candle market.candles%ROWTYPE;
    v_vela int8;
    v_cobertura int8;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: the feed runs only in READ COMMITTED';
    END IF;
    SELECT * INTO v_candle FROM market.candles c
    WHERE c.series = 'last' AND c.market = NEW.market AND c.symbol = NEW.symbol
      AND c.open_time = NEW.minute
      AND c.state IN ('cerrada_rest', 'cerrada_cruzada', 'discrepante');
    IF NOT FOUND
        OR v_candle.recorded_at <> NEW.candle_recorded_at
        OR v_candle.open <> NEW.candle_open OR v_candle.high <> NEW.candle_high
        OR v_candle.low <> NEW.candle_low OR v_candle.close <> NEW.candle_close
        OR v_candle.volume IS DISTINCT FROM NEW.candle_volume
    THEN
        RAISE EXCEPTION 'market: the check of % % % is not of its REST candle',
            NEW.market, NEW.symbol, NEW.minute;
    END IF;
    -- the lowest batch_id with its mark not before the candle: the marks never go back, so
    -- the first by mark and batch_id (feed_batches_marca)
    SELECT b.batch_id INTO v_vela
    FROM market.feed_batches b WHERE b.hasta >= v_candle.recorded_at
    ORDER BY b.hasta, b.batch_id LIMIT 1;
    SELECT min(a.batch_id) INTO v_cobertura
    FROM market.feed_coverage a
    WHERE a.kind = 'abierta' AND a.market = NEW.market AND a.symbol = NEW.symbol
      AND a.desde <= NEW.minute
      AND NOT EXISTS (
          SELECT 1 FROM market.feed_coverage z
          WHERE z.interest_id = a.interest_id AND z.kind = 'cerrada'
            AND z.hasta < NEW.minute + interval '1 minute'
      );
    IF v_vela IS DISTINCT FROM NEW.corte_vela
        OR v_cobertura IS DISTINCT FROM NEW.corte_cobertura
        OR NOT EXISTS (
            SELECT 1 FROM market.feed_batches b
            WHERE b.batch_id = greatest(v_vela, v_cobertura) AND b.sha256 = NEW.corte_sha256
        )
    THEN
        RAISE EXCEPTION 'market: the cut of the check of % % % is not that of the base',
            NEW.market, NEW.symbol, NEW.minute;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER feed_rest_checks_contraste
    BEFORE INSERT ON market.feed_rest_checks
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_rest_check();

-- The row of a batch closes it: it follows the previous one without going back, its lost
-- interval comes after the previous mark, it counts exactly the rows written for it, and
-- none of them was received at or after its mark (§7.3.4).
CREATE FUNCTION market.check_feed_batch() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_previous timestamptz;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: the feed runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9313);
    IF NEW.previous IS NOT NULL THEN
        SELECT b.hasta INTO v_previous
        FROM market.feed_batches b WHERE b.batch_id = NEW.previous;
        IF NOT FOUND OR NEW.hasta < v_previous THEN
            RAISE EXCEPTION 'market: the batch % goes back from its previous one', NEW.batch_id;
        END IF;
        IF NEW.lost_from IS NOT NULL AND NEW.lost_from < v_previous THEN
            RAISE EXCEPTION 'market: the lost interval of % starts before the previous mark',
                NEW.batch_id;
        END IF;
    END IF;
    IF NEW.trades <> (SELECT count(*) FROM market.feed_trades t WHERE t.batch_id = NEW.batch_id)
        OR NEW.marks <> (SELECT count(*) FROM market.feed_marks t WHERE t.batch_id = NEW.batch_id)
        OR NEW.books <> (SELECT count(*) FROM market.feed_books t WHERE t.batch_id = NEW.batch_id)
        OR NEW.proofs <> (SELECT count(*) FROM market.feed_proofs t WHERE t.batch_id = NEW.batch_id)
        OR NEW.disconnections <> (
            SELECT count(*) FROM market.feed_disconnections t WHERE t.batch_id = NEW.batch_id
        )
        OR NEW.coverage <> (
            SELECT count(*) FROM market.feed_coverage t WHERE t.batch_id = NEW.batch_id
        )
    THEN
        RAISE EXCEPTION 'market: the batch % does not count its rows', NEW.batch_id;
    END IF;
    IF EXISTS (
        SELECT 1 FROM market.feed_trades t
        WHERE t.batch_id = NEW.batch_id AND t.recibido >= NEW.hasta
    ) OR EXISTS (
        SELECT 1 FROM market.feed_marks t
        WHERE t.batch_id = NEW.batch_id AND t.recibido >= NEW.hasta
    ) OR EXISTS (
        SELECT 1 FROM market.feed_books t
        WHERE t.batch_id = NEW.batch_id AND t.recibido >= NEW.hasta
    ) OR EXISTS (
        SELECT 1 FROM market.feed_proofs t
        WHERE t.batch_id = NEW.batch_id AND t.recibido >= NEW.hasta
    ) OR EXISTS (
        SELECT 1 FROM market.feed_disconnections t
        WHERE t.batch_id = NEW.batch_id AND t.recibido >= NEW.hasta
    ) OR EXISTS (
        SELECT 1 FROM market.feed_coverage t
        WHERE t.batch_id = NEW.batch_id AND (t.desde >= NEW.hasta OR t.hasta > NEW.hasta)
    ) THEN
        RAISE EXCEPTION 'market: the batch % has a row at or after its mark', NEW.batch_id;
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER feed_batches_cierre
    BEFORE INSERT ON market.feed_batches
    FOR EACH ROW EXECUTE FUNCTION market.check_feed_batch();

-- The partitions of the four volume tables for [today - 1, today + 14] in UTC: the rows are
-- received now (the ring and the batches kept while the base is down go back at most ten
-- minutes). A partition that exists must be the one expected, as in prepare_partitions.
CREATE FUNCTION market.feed_prepare_partitions() RETURNS int4
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_offset int4;
    v_day date;
    v_table text;
    v_name text;
    v_bounds text;
    v_created int4 := 0;
BEGIN
    PERFORM pg_advisory_xact_lock(9310);
    FOR v_offset IN -1..14 LOOP
        v_day := current_date + v_offset;
        v_bounds := format(
            'FOR VALUES FROM (%L) TO (%L)',
            v_day::timestamp AT TIME ZONE 'UTC',
            (v_day + 1)::timestamp AT TIME ZONE 'UTC'
        );
        FOREACH v_table IN ARRAY ARRAY[
            'feed_trades', 'feed_marks', 'feed_books', 'feed_proofs'
        ] LOOP
            v_name := v_table || '_p' || to_char(v_day, 'YYYYMMDD');
            IF to_regclass(format('market.%I', v_name)) IS NULL THEN
                EXECUTE format(
                    'CREATE TABLE market.%I PARTITION OF market.%I FOR VALUES FROM (%L) TO (%L)',
                    v_name, v_table,
                    v_day::timestamp AT TIME ZONE 'UTC',
                    (v_day + 1)::timestamp AT TIME ZONE 'UTC'
                );
                v_created := v_created + 1;
            ELSIF NOT EXISTS (
                SELECT 1
                FROM pg_catalog.pg_inherits i
                JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
                WHERE i.inhrelid = to_regclass(format('market.%I', v_name))
                  AND i.inhparent = to_regclass(format('market.%I', v_table))
                  AND pg_catalog.pg_get_expr(c.relpartbound, c.oid) = v_bounds
                  AND c.relowner = 'kbot_owner'::regrole
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_catalog.aclexplode(c.relacl) a
                      WHERE a.grantee <> c.relowner
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM pg_catalog.pg_attribute t, pg_catalog.aclexplode(t.attacl) a
                      WHERE t.attrelid = c.oid AND t.attnum > 0 AND a.grantee <> c.relowner
                  )
            ) THEN
                RAISE EXCEPTION 'market: % exists and is not the expected partition', v_name;
            END IF;
        END LOOP;
    END LOOP;
    RETURN v_created;
END
$$;

-- The pruning (§7.3.7): a day of the four volume tables goes only if it has more than 14 days
-- and is before the desde of every open hold. The same lock as feed_hold_open, so a hold
-- never opens on a day being dropped. Returns how many partitions it dropped.
CREATE FUNCTION market.feed_drop_day(p_day date) RETURNS int4
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_table text;
    v_name text;
    v_bounds text;
    v_dropped int4 := 0;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: feed_drop_day runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9311);
    IF p_day IS NULL OR p_day >= current_date - 14 THEN
        RAISE EXCEPTION 'market: the feed of % is not older than 14 days', p_day;
    END IF;
    IF EXISTS (
        SELECT 1
        FROM market.feed_holds h
        WHERE h.kind = 'abierta'
          AND h.desde < (p_day + 1)::timestamp AT TIME ZONE 'UTC'
          AND NOT EXISTS (
              SELECT 1 FROM market.feed_holds c
              WHERE c.hold_id = h.hold_id AND c.kind = 'cerrada'
          )
    ) THEN
        RAISE EXCEPTION 'market: an open hold keeps the feed of %', p_day;
    END IF;
    v_bounds := format(
        'FOR VALUES FROM (%L) TO (%L)',
        p_day::timestamp AT TIME ZONE 'UTC',
        (p_day + 1)::timestamp AT TIME ZONE 'UTC'
    );
    FOREACH v_table IN ARRAY ARRAY['feed_trades', 'feed_marks', 'feed_books', 'feed_proofs']
    LOOP
        v_name := v_table || '_p' || to_char(p_day, 'YYYYMMDD');
        CONTINUE WHEN to_regclass(format('market.%I', v_name)) IS NULL;
        IF NOT EXISTS (
            SELECT 1
            FROM pg_catalog.pg_inherits i
            JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
            WHERE i.inhrelid = to_regclass(format('market.%I', v_name))
              AND i.inhparent = to_regclass(format('market.%I', v_table))
              AND pg_catalog.pg_get_expr(c.relpartbound, c.oid) = v_bounds
        ) THEN
            RAISE EXCEPTION 'market: % is not the expected partition', v_name;
        END IF;
        EXECUTE format('ALTER TABLE market.%I DETACH PARTITION market.%I', v_table, v_name);
        EXECUTE format('DROP TABLE market.%I', v_name);
        v_dropped := v_dropped + 1;
    END LOOP;
    RETURN v_dropped;
END
$$;

-- The alta or the baja of an owner's interest in an instrument (§7.3.3). An alta while its
-- owner has one open, or a baja without one, is refused; the same call twice gives what
-- exists. Returns the id of the row.
CREATE FUNCTION market.feed_interest_set(
    p_market text, p_symbol text, p_reason text, p_owner text, p_on bool
) RETURNS int8
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_open int8;
    v_id int8;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: feed_interest_set runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9312);
    SELECT a.interest_id INTO v_open
    FROM market.feed_interest a
    WHERE a.kind = 'alta' AND a.market = p_market AND a.symbol = p_symbol
      AND a.reason = p_reason AND a.owner = p_owner
      AND NOT EXISTS (SELECT 1 FROM market.feed_interest b WHERE b.alta = a.interest_id);
    IF p_on THEN
        IF v_open IS NOT NULL THEN
            RETURN v_open;
        END IF;
        INSERT INTO market.feed_interest (market, symbol, reason, owner, kind)
        VALUES (p_market, p_symbol, p_reason, p_owner, 'alta');
        SELECT a.interest_id INTO v_id
        FROM market.feed_interest a
        WHERE a.kind = 'alta' AND a.market = p_market AND a.symbol = p_symbol
          AND a.reason = p_reason AND a.owner = p_owner
          AND NOT EXISTS (SELECT 1 FROM market.feed_interest b WHERE b.alta = a.interest_id);
        RETURN v_id;
    END IF;
    IF v_open IS NULL THEN
        SELECT b.interest_id INTO v_id
        FROM market.feed_interest b
        JOIN market.feed_interest a ON a.interest_id = b.alta
        WHERE a.market = p_market AND a.symbol = p_symbol AND a.reason = p_reason
          AND a.owner = p_owner
        ORDER BY b.interest_id DESC
        LIMIT 1;
        IF v_id IS NULL THEN
            RAISE EXCEPTION 'market: no interest of % in % % to lower', p_owner, p_market,
                p_symbol;
        END IF;
        RETURN v_id;
    END IF;
    INSERT INTO market.feed_interest (market, symbol, reason, owner, kind, alta)
    VALUES (p_market, p_symbol, p_reason, p_owner, 'baja', v_open);
    SELECT b.interest_id INTO v_id FROM market.feed_interest b WHERE b.alta = v_open;
    RETURN v_id;
END
$$;

-- A hold of an open life (§7.3.7, F5E3-04): opened at the alta of its interest, once its
-- answer is written, with desde the oldest dependency: the least recibido among the start of
-- the coverage that answers the alta, the last book of each depth of the instrument, the
-- last proof of its market and its last mark, all received by the cut of the alta, its
-- recorded_at (F5E3B-03): what arrives later never replaces them, however late the hold is
-- opened or retried. Refused without an open answer. The same hold twice gives what exists.
CREATE FUNCTION market.feed_hold_open(p_hold uuid, p_interest int8) RETURNS timestamptz
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
DECLARE
    v_alta market.feed_interest%ROWTYPE;
    v_desde timestamptz;
    v_existing market.feed_holds%ROWTYPE;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: feed_hold_open runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9311);
    SELECT * INTO v_existing FROM market.feed_holds h
    WHERE h.hold_id = p_hold AND h.kind = 'abierta';
    IF FOUND THEN
        IF v_existing.interest_id IS DISTINCT FROM p_interest THEN
            RAISE EXCEPTION 'market: the hold % is of another interest', p_hold;
        END IF;
        RETURN v_existing.desde;
    END IF;
    SELECT * INTO v_alta FROM market.feed_interest a
    WHERE a.interest_id = p_interest AND a.kind = 'alta';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'market: no alta %', p_interest;
    END IF;
    SELECT c.desde INTO v_desde FROM market.feed_coverage c
    WHERE c.interest_id = p_interest AND c.kind = 'abierta';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'market: the alta % has no open coverage', p_interest;
    END IF;
    v_desde := LEAST(
        v_desde,
        -- the last book of each depth and the last proof, looked for by their second, which is
        -- the one of their reception and the key of both tables: not the whole retention
        (
            SELECT min(x.recibido) FROM (VALUES (5), (50)) d (depth) CROSS JOIN LATERAL (
                SELECT b.recibido FROM market.feed_books b
                WHERE b.market = v_alta.market AND b.symbol = v_alta.symbol AND b.depth = d.depth
                  AND b.segundo <= v_alta.recorded_at AND b.recibido <= v_alta.recorded_at
                ORDER BY b.segundo DESC, b.recibido DESC LIMIT 1
            ) x
        ),
        (
            SELECT p.recibido FROM market.feed_proofs p
            WHERE p.market = v_alta.market AND p.segundo <= v_alta.recorded_at
              AND p.recibido <= v_alta.recorded_at
            ORDER BY p.segundo DESC LIMIT 1
        ),
        (
            SELECT max(m.recibido) FROM market.feed_marks m
            WHERE v_alta.market = 'FUTURES' AND m.symbol = v_alta.symbol
              AND m.recibido <= v_alta.recorded_at
        )
    );
    INSERT INTO market.feed_holds (hold_id, kind, interest_id, desde)
    VALUES (p_hold, 'abierta', p_interest, v_desde);
    RETURN v_desde;
END
$$;

-- The close of a hold: once its life ends (§7.3.7). Refused without its opening; the same
-- close twice changes nothing, also two at once: it takes 9311, as the opening and the
-- pruning, and reads after it in READ COMMITTED, so the second sees the first (F5E3B-05).
CREATE FUNCTION market.feed_hold_close(p_hold uuid) RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = market, pg_temp
    SET TimeZone = 'UTC'
    SET lock_timeout = '5s'
AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'market: feed_hold_close runs only in READ COMMITTED';
    END IF;
    PERFORM pg_advisory_xact_lock(9311);
    IF NOT EXISTS (
        SELECT 1 FROM market.feed_holds h WHERE h.hold_id = p_hold AND h.kind = 'abierta'
    ) THEN
        RAISE EXCEPTION 'market: no hold % to close', p_hold;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM market.feed_holds h WHERE h.hold_id = p_hold AND h.kind = 'cerrada'
    ) THEN
        INSERT INTO market.feed_holds (hold_id, kind) VALUES (p_hold, 'cerrada');
    END IF;
END
$$;

REVOKE ALL ON FUNCTION market.check_feed_row() FROM PUBLIC;
REVOKE ALL ON FUNCTION market.check_feed_batch() FROM PUBLIC;
REVOKE ALL ON FUNCTION market.check_feed_coverage() FROM PUBLIC;
REVOKE ALL ON FUNCTION market.check_feed_rest_check() FROM PUBLIC;
REVOKE ALL ON FUNCTION market.feed_prepare_partitions() FROM PUBLIC;
REVOKE ALL ON FUNCTION market.feed_drop_day(date) FROM PUBLIC;
REVOKE ALL ON FUNCTION market.feed_interest_set(text, text, text, text, bool) FROM PUBLIC;
REVOKE ALL ON FUNCTION market.feed_hold_open(uuid, int8) FROM PUBLIC;
REVOKE ALL ON FUNCTION market.feed_hold_close(uuid) FROM PUBLIC;

-- The recorder writes the feed and reads the interest; the archive prepares and prunes the
-- volume tables through their two functions. Nobody else writes the feed. The readers of
-- svc-broker and svc-risk come with F5-E5 and F5-E6.
GRANT SELECT, INSERT ON TABLE
    market.feed_batches, market.feed_trades, market.feed_marks, market.feed_books,
    market.feed_proofs, market.feed_disconnections, market.feed_coverage,
    market.feed_rest_checks
    TO kbot_ingest;
GRANT SELECT ON TABLE market.feed_interest TO kbot_ingest;
GRANT EXECUTE ON FUNCTION market.feed_prepare_partitions(), market.feed_drop_day(date)
    TO kbot_archive;

-- kbot_fn_owner: exactly what the three functions of the interest and the holds need. Nobody
-- executes them in F5-E3: F5-E4 and F5-E5 grant them.
GRANT USAGE ON SCHEMA market TO kbot_fn_owner;
GRANT SELECT, INSERT ON TABLE market.feed_interest, market.feed_holds TO kbot_fn_owner;
GRANT SELECT ON TABLE
    market.feed_coverage, market.feed_books, market.feed_proofs, market.feed_marks
    TO kbot_fn_owner;

-- The statements that run as the administrator that applies the migrations (as in 0006 and
-- 0007): only it can give a function to kbot_fn_owner, each one between RESET ROLE and SET
-- ROLE.
RESET ROLE;
ALTER FUNCTION market.feed_interest_set(text, text, text, text, bool) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION market.feed_hold_open(uuid, int8) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
RESET ROLE;
ALTER FUNCTION market.feed_hold_close(uuid) OWNER TO kbot_fn_owner;
SET ROLE kbot_owner;
