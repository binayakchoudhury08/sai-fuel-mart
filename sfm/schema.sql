-- Sai Fuel Mart v2 schema. Lives in its own Postgres schema "pump" so the
-- old tables in "public" are never touched. Every statement is idempotent:
-- this file runs on every app start and only creates what is missing.

CREATE SCHEMA IF NOT EXISTS pump;

-- ---------------------------------------------------------------- users
CREATE TABLE IF NOT EXISTS pump.users (
    id              SERIAL PRIMARY KEY,
    username        TEXT NOT NULL UNIQUE,
    full_name       TEXT NOT NULL DEFAULT '',
    password_hash   TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('owner','manager','operator')),
    active          BOOLEAN NOT NULL DEFAULT TRUE,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until    TIMESTAMPTZ,
    must_change_pw  BOOLEAN NOT NULL DEFAULT FALSE,
    last_login_at   TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pump.settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pump.counters (
    name  TEXT PRIMARY KEY,
    value BIGINT NOT NULL DEFAULT 0
);

-- one row per submitted form; a second submit of the same form is rejected
CREATE TABLE IF NOT EXISTS pump.form_tokens (
    token   TEXT PRIMARY KEY,
    used_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------- fuel
CREATE TABLE IF NOT EXISTS pump.fuels (
    code   TEXT PRIMARY KEY,
    name   TEXT NOT NULL,
    unit   TEXT NOT NULL DEFAULT 'L',
    active BOOLEAN NOT NULL DEFAULT TRUE,
    sort   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pump.fuel_rates (
    id             SERIAL PRIMARY KEY,
    fuel_code      TEXT NOT NULL REFERENCES pump.fuels(code),
    effective_from DATE NOT NULL,
    rate           NUMERIC(10,2) NOT NULL CHECK (rate >= 0),
    created_by     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (fuel_code, effective_from)
);

CREATE TABLE IF NOT EXISTS pump.tanks (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    fuel_code   TEXT NOT NULL REFERENCES pump.fuels(code),
    capacity_l  NUMERIC(12,2) NOT NULL DEFAULT 0,
    active      BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS pump.nozzles (
    id         SERIAL PRIMARY KEY,
    name       TEXT NOT NULL,
    machine_no TEXT NOT NULL DEFAULT '',
    fuel_code  TEXT NOT NULL REFERENCES pump.fuels(code),
    tank_id    INTEGER REFERENCES pump.tanks(id),
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    sort       INTEGER NOT NULL DEFAULT 0,
    legacy_id  INTEGER
);

-- ---------------------------------------------------------------- day
CREATE TABLE IF NOT EXISTS pump.days (
    business_date DATE PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','submitted','locked')),
    counted_cash  NUMERIC(14,2),
    denominations JSONB,
    notes         TEXT NOT NULL DEFAULT '',
    snapshot      JSONB,
    is_legacy     BOOLEAN NOT NULL DEFAULT FALSE,
    legacy_totals JSONB,
    submitted_by  TEXT, submitted_at TIMESTAMPTZ,
    locked_by     TEXT, locked_at    TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pump.nozzle_readings (
    id              SERIAL PRIMARY KEY,
    business_date   DATE NOT NULL,
    nozzle_id       INTEGER NOT NULL REFERENCES pump.nozzles(id),
    opening         NUMERIC(14,2) NOT NULL,
    closing         NUMERIC(14,2) NOT NULL,
    testing         NUMERIC(10,2) NOT NULL DEFAULT 0,
    rate            NUMERIC(10,2) NOT NULL,
    opening_override_reason TEXT,
    updated_by      TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (business_date, nozzle_id),
    CHECK (closing >= opening),
    CHECK (testing >= 0)
);

CREATE TABLE IF NOT EXISTS pump.collection_modes (
    id     SERIAL PRIMARY KEY,
    name   TEXT NOT NULL UNIQUE,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    sort   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pump.day_collections (
    business_date DATE NOT NULL,
    mode_id       INTEGER NOT NULL REFERENCES pump.collection_modes(id),
    amount        NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (amount >= 0),
    updated_by    TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (business_date, mode_id)
);

CREATE TABLE IF NOT EXISTS pump.expenses (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    category      TEXT NOT NULL DEFAULT 'General',
    description   TEXT NOT NULL DEFAULT '',
    amount        NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    from_counter  BOOLEAN NOT NULL DEFAULT TRUE,
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);

-- ---------------------------------------------------------------- parties
CREATE TABLE IF NOT EXISTS pump.parties (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    mobile        TEXT NOT NULL DEFAULT '',
    vehicles      TEXT NOT NULL DEFAULT '',
    address       TEXT NOT NULL DEFAULT '',
    gstin         TEXT NOT NULL DEFAULT '',
    credit_limit  NUMERIC(14,2) NOT NULL DEFAULT 0,
    bill_discount NUMERIC(14,2) NOT NULL DEFAULT 0,
    active        BOOLEAN NOT NULL DEFAULT TRUE,
    legacy_id     INTEGER,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS parties_name_uniq ON pump.parties (LOWER(TRIM(name)));

-- The ONLY place a party's money moves. Balance = SUM(debit) - SUM(credit)
-- over rows that are not voided. Nothing stores a running total.
CREATE TABLE IF NOT EXISTS pump.party_txns (
    id            SERIAL PRIMARY KEY,
    party_id      INTEGER NOT NULL REFERENCES pump.parties(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN
                  ('opening','fuel','lube','cash_advance','payment','discount','adjustment')),
    fuel_code     TEXT REFERENCES pump.fuels(code),
    lube_product_id INTEGER,
    qty           NUMERIC(12,2) NOT NULL DEFAULT 0,
    rate          NUMERIC(10,2) NOT NULL DEFAULT 0,
    debit         NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (debit >= 0),
    credit        NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (credit >= 0),
    pay_mode      TEXT,
    reference     TEXT NOT NULL DEFAULT '',
    vehicle_no    TEXT NOT NULL DEFAULT '',
    challan_no    TEXT NOT NULL DEFAULT '',
    slip_no       TEXT NOT NULL DEFAULT '',
    receipt_no    TEXT UNIQUE,
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    edited_by     TEXT, edited_at  TIMESTAMPTZ,
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ,
    is_legacy     BOOLEAN NOT NULL DEFAULT FALSE,
    CHECK (debit = 0 OR credit = 0)
);
CREATE INDEX IF NOT EXISTS party_txns_party_idx ON pump.party_txns (party_id, business_date, id);
CREATE INDEX IF NOT EXISTS party_txns_date_idx  ON pump.party_txns (business_date);

-- ---------------------------------------------------------------- lube
CREATE TABLE IF NOT EXISTS pump.lube_products (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    unit          TEXT NOT NULL DEFAULT 'pcs',
    sale_rate     NUMERIC(10,2) NOT NULL DEFAULT 0,
    reorder_level NUMERIC(10,2) NOT NULL DEFAULT 5,
    active        BOOLEAN NOT NULL DEFAULT TRUE,
    legacy_id     INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS lube_products_name_uniq ON pump.lube_products (LOWER(TRIM(name)));

-- stock = SUM(qty) of non-voided moves; sales are negative qty
CREATE TABLE IF NOT EXISTS pump.lube_moves (
    id            SERIAL PRIMARY KEY,
    product_id    INTEGER NOT NULL REFERENCES pump.lube_products(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('opening','purchase','sale','return','adjust')),
    qty           NUMERIC(12,2) NOT NULL,
    rate          NUMERIC(10,2) NOT NULL DEFAULT 0,
    amount        NUMERIC(14,2) NOT NULL DEFAULT 0,
    pay_mode      TEXT,
    party_txn_id  INTEGER REFERENCES pump.party_txns(id),
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS lube_moves_idx ON pump.lube_moves (product_id, business_date);
CREATE INDEX IF NOT EXISTS lube_moves_date_idx ON pump.lube_moves (business_date);

-- ---------------------------------------------------------------- tanks
CREATE TABLE IF NOT EXISTS pump.tank_dips (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    tank_id       INTEGER NOT NULL REFERENCES pump.tanks(id),
    dip_mm        NUMERIC(10,2) NOT NULL DEFAULT 0,
    volume_l      NUMERIC(12,2) NOT NULL,
    water_mm      NUMERIC(10,2) NOT NULL DEFAULT 0,
    temperature_c NUMERIC(6,2),
    density       NUMERIC(8,2),
    source        TEXT NOT NULL DEFAULT 'manual',
    atg           JSONB,
    updated_by    TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (business_date, tank_id)
);

CREATE TABLE IF NOT EXISTS pump.fuel_receipts (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    tank_id       INTEGER NOT NULL REFERENCES pump.tanks(id),
    invoice_no    TEXT NOT NULL DEFAULT '',
    vehicle_no    TEXT NOT NULL DEFAULT '',
    invoice_qty_l NUMERIC(12,2) NOT NULL DEFAULT 0,
    received_qty_l NUMERIC(12,2) NOT NULL CHECK (received_qty_l >= 0),
    dip_before_mm NUMERIC(10,2),
    dip_after_mm  NUMERIC(10,2),
    challan_density NUMERIC(8,2),
    observed_density NUMERIC(8,2),
    temperature_c NUMERIC(6,2),
    invoice_amount NUMERIC(14,2) NOT NULL DEFAULT 0,
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);

-- ---------------------------------------------------------------- staff
CREATE TABLE IF NOT EXISTS pump.staff (
    id             SERIAL PRIMARY KEY,
    emp_code       TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    phone          TEXT NOT NULL DEFAULT '',
    designation    TEXT NOT NULL DEFAULT '',
    monthly_salary NUMERIC(12,2) NOT NULL DEFAULT 0,
    joined_on      DATE,
    bank_account   TEXT NOT NULL DEFAULT '',
    active         BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS pump.attendance (
    staff_id   INTEGER NOT NULL REFERENCES pump.staff(id),
    work_date  DATE NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('P','H','A','L','O')),
    updated_by TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (staff_id, work_date)
);

CREATE TABLE IF NOT EXISTS pump.staff_payments (
    id            SERIAL PRIMARY KEY,
    staff_id      INTEGER NOT NULL REFERENCES pump.staff(id),
    business_date DATE NOT NULL,
    for_month     TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('advance','salary','bonus')),
    amount        NUMERIC(12,2) NOT NULL CHECK (amount > 0),
    pay_mode      TEXT NOT NULL DEFAULT 'Cash from counter',
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);

-- ---------------------------------------------------------------- proofs
CREATE TABLE IF NOT EXISTS pump.proofs (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    category      TEXT NOT NULL DEFAULT 'General',
    note          TEXT NOT NULL DEFAULT '',
    file_url      TEXT NOT NULL DEFAULT '',
    latitude      TEXT, longitude TEXT,
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------- audit
CREATE TABLE IF NOT EXISTS pump.audit_log (
    id            BIGSERIAL PRIMARY KEY,
    at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    username      TEXT, role TEXT, ip TEXT,
    action        TEXT NOT NULL,
    entity        TEXT NOT NULL,
    entity_id     TEXT,
    business_date DATE,
    summary       TEXT NOT NULL DEFAULT '',
    before_data   JSONB,
    after_data    JSONB
);
CREATE INDEX IF NOT EXISTS audit_at_idx ON pump.audit_log (at DESC);

-- Tamper guards: the app can never rewrite history.
CREATE OR REPLACE FUNCTION pump.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'Records in % cannot be %d. Use void instead.', TG_TABLE_NAME, LOWER(TG_OP);
END; $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS audit_log_readonly ON pump.audit_log;
CREATE TRIGGER audit_log_readonly BEFORE UPDATE OR DELETE ON pump.audit_log
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

DROP TRIGGER IF EXISTS party_txns_nodelete ON pump.party_txns;
CREATE TRIGGER party_txns_nodelete BEFORE DELETE ON pump.party_txns
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

DROP TRIGGER IF EXISTS lube_moves_nodelete ON pump.lube_moves;
CREATE TRIGGER lube_moves_nodelete BEFORE DELETE ON pump.lube_moves
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

DROP TRIGGER IF EXISTS expenses_nodelete ON pump.expenses;
CREATE TRIGGER expenses_nodelete BEFORE DELETE ON pump.expenses
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

DROP TRIGGER IF EXISTS staff_payments_nodelete ON pump.staff_payments;
CREATE TRIGGER staff_payments_nodelete BEFORE DELETE ON pump.staff_payments
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

DROP TRIGGER IF EXISTS fuel_receipts_nodelete ON pump.fuel_receipts;
CREATE TRIGGER fuel_receipts_nodelete BEFORE DELETE ON pump.fuel_receipts
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

-- ---------------------------------------------------------------- seed
INSERT INTO pump.fuels (code, name, unit, sort) VALUES
    ('MS',  'Petrol (MS)', 'L', 1),
    ('HSD', 'Diesel (HSD)', 'L', 2),
    ('CNG', 'CNG', 'kg', 3)
ON CONFLICT (code) DO NOTHING;

INSERT INTO pump.collection_modes (name, sort) VALUES
    ('PhonePe', 1), ('Card swipe', 2), ('HP Pay', 3), ('HPCL OTP / Fleet card', 4), ('Other UPI', 5)
ON CONFLICT (name) DO NOTHING;

INSERT INTO pump.settings (key, value) VALUES
    ('station_name', 'Sai Fuel Mart'),
    ('station_address', ''),
    ('station_phone', ''),
    ('station_gstin', ''),
    ('backdate_days', '2'),
    ('cash_tolerance', '100'),
    ('variance_alert_pct', '0.6')
ON CONFLICT (key) DO NOTHING;

-- Locked days are enforced by the database itself, not only the app.
CREATE OR REPLACE FUNCTION pump.guard_locked_day() RETURNS trigger AS $$
DECLARE d DATE;
BEGIN
    IF TG_OP = 'DELETE' THEN d := OLD.business_date; ELSE d := NEW.business_date; END IF;
    IF EXISTS (SELECT 1 FROM pump.days WHERE business_date = d AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', d;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.business_date <> NEW.business_date AND
       EXISTS (SELECT 1 FROM pump.days WHERE business_date = OLD.business_date AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', OLD.business_date;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END; $$ LANGUAGE plpgsql;

DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['nozzle_readings','day_collections','expenses','party_txns',
                             'lube_moves','fuel_receipts','staff_payments','tank_dips']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON pump.%I', t || '_lockguard', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE INSERT OR UPDATE OR DELETE ON pump.%I
                        FOR EACH ROW EXECUTE FUNCTION pump.guard_locked_day()', t || '_lockguard', t);
    END LOOP;
END $$;

-- ================================================================ v2.1 additions (restored v1 features)
-- One credit-transport register row = diesel + cash taken by the driver, with a per-day SL No.
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS cash_taken NUMERIC(14,2) NOT NULL DEFAULT 0;
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS sl_no INTEGER;
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS pay_for TEXT;
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS corrected_from INTEGER;
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'party_txns_cash_taken_chk') THEN
        ALTER TABLE pump.party_txns ADD CONSTRAINT party_txns_cash_taken_chk
            CHECK (cash_taken >= 0 AND cash_taken <= debit);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS party_txns_sl_idx ON pump.party_txns (business_date, sl_no);

-- per-litre discount printed on the transport bill (old Settings → Transporter discounts)
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS discount_per_litre NUMERIC(8,2) NOT NULL DEFAULT 0;

-- detailed tanker receipt (old Fuel Receipts page)
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS order_no TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS carrier_no TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS carrier_name TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS po_no TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS po_date DATE;
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS water_checked TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS compartments JSONB;
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS receipt_group TEXT;
ALTER TABLE pump.fuel_receipts ADD COLUMN IF NOT EXISTS dip_variance_mm NUMERIC(10,2);

-- structured proofs (dip check / nozzle testing / stock status, photo + video)
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS fuel_code TEXT;
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS stock_status TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS video_url TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS proof_time TEXT NOT NULL DEFAULT '';

ALTER TABLE pump.staff ADD COLUMN IF NOT EXISTS department TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.staff ADD COLUMN IF NOT EXISTS shift TEXT NOT NULL DEFAULT '';

-- ================================================================ v2.2: indexes for years of data
CREATE INDEX IF NOT EXISTS nozzle_readings_nozzle_date_idx ON pump.nozzle_readings (nozzle_id, business_date DESC);
CREATE INDEX IF NOT EXISTS party_txns_date_kind_idx ON pump.party_txns (business_date, kind) WHERE NOT voided;
CREATE INDEX IF NOT EXISTS party_txns_party_live_idx ON pump.party_txns (party_id) INCLUDE (debit, credit) WHERE NOT voided;
CREATE INDEX IF NOT EXISTS attendance_date_idx ON pump.attendance (work_date);
CREATE INDEX IF NOT EXISTS staff_payments_month_idx ON pump.staff_payments (for_month);
CREATE INDEX IF NOT EXISTS staff_payments_date_idx ON pump.staff_payments (business_date);
CREATE INDEX IF NOT EXISTS expenses_date_idx ON pump.expenses (business_date);
CREATE INDEX IF NOT EXISTS fuel_receipts_date_idx ON pump.fuel_receipts (business_date);
CREATE INDEX IF NOT EXISTS tank_dips_tank_date_idx ON pump.tank_dips (tank_id, business_date DESC);
CREATE INDEX IF NOT EXISTS audit_date_idx ON pump.audit_log (business_date);
CREATE INDEX IF NOT EXISTS audit_user_idx ON pump.audit_log (username, id DESC);
CREATE INDEX IF NOT EXISTS proofs_date_idx ON pump.proofs (business_date, category);
CREATE INDEX IF NOT EXISTS day_collections_date_idx ON pump.day_collections (business_date);
-- refresh planner statistics after big imports (cheap, safe to run on every start)
ANALYZE pump.party_txns;
ANALYZE pump.nozzle_readings;

-- ================================================================ v2.3: live camera proofs
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS capture_mode TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS captured_at TIMESTAMPTZ;
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS gps_accuracy_m NUMERIC(8,1);
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS device TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS photo_path TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS video_path TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS photo_bytes INTEGER;
ALTER TABLE pump.proofs ADD COLUMN IF NOT EXISTS video_bytes INTEGER;

-- ================================================================ v3.0: daily-closing credit totals per transporter
-- What the closing person writes for each transporter for the day; reconciled against the slip entries.
CREATE TABLE IF NOT EXISTS pump.day_credit (
    business_date DATE NOT NULL,
    party_id      INTEGER NOT NULL REFERENCES pump.parties(id),
    amount        NUMERIC(14,2) NOT NULL CHECK (amount >= 0),
    updated_by    TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (business_date, party_id)
);
DROP TRIGGER IF EXISTS day_credit_lockguard ON pump.day_credit;
CREATE TRIGGER day_credit_lockguard BEFORE INSERT OR UPDATE OR DELETE ON pump.day_credit
    FOR EACH ROW EXECUTE FUNCTION pump.guard_locked_day();

-- live-photo attendance
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS photo_path TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS captured_at TIMESTAMPTZ;
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS latitude TEXT;
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS longitude TEXT;
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS marked_via TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';

-- v3.0: Admin role
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_role_check'
               AND pg_get_constraintdef(oid) NOT LIKE '%admin%') THEN
        ALTER TABLE pump.users DROP CONSTRAINT users_role_check;
        ALTER TABLE pump.users ADD CONSTRAINT users_role_check CHECK (role IN ('owner','admin','manager','operator'));
    END IF;
END $$;

-- ================================================================ v3.1: temporary access grants (owner → a user)
CREATE TABLE IF NOT EXISTS pump.access_grants (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES pump.users(id),
    perms         TEXT NOT NULL,                 -- comma-separated permission keys
    date_from     DATE NOT NULL,
    date_to       DATE NOT NULL,
    valid_until   TIMESTAMPTZ NOT NULL,
    reason        TEXT NOT NULL DEFAULT '',
    reopened_days DATE[] NOT NULL DEFAULT '{}',  -- locked days this grant opened; locked again when it ends
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at    TIMESTAMPTZ, revoked_by TEXT,
    closed_at     TIMESTAMPTZ,                   -- when its days were locked again
    CHECK (date_to >= date_from)
);
CREATE INDEX IF NOT EXISTS access_grants_user_idx ON pump.access_grants (user_id, valid_until);

-- v3.2: attendance check-out by live photo
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS checkout_at TIMESTAMPTZ;
ALTER TABLE pump.attendance ADD COLUMN IF NOT EXISTS checkout_photo_path TEXT NOT NULL DEFAULT '';

-- ================================================================ v3.4: credit transport slips are never locked (last 31 days)
-- Slip entries (fuel / cash taken) may be added, edited or deleted on any day of the last 31 days, even when the
-- Daily closing of that day is locked. Every other kind of entry stays protected by the locked-day guard.
CREATE OR REPLACE FUNCTION pump.guard_locked_day() RETURNS trigger AS $$
DECLARE d DATE; k TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN d := OLD.business_date; ELSE d := NEW.business_date; END IF;
    IF TG_TABLE_NAME = 'party_txns' THEN
        IF TG_OP = 'DELETE' THEN k := OLD.kind; ELSE k := NEW.kind; END IF;
        IF k IN ('fuel', 'cash_advance') AND d >= (NOW() AT TIME ZONE 'Asia/Kolkata')::date - 31 THEN
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pump.days WHERE business_date = d AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', d;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.business_date <> NEW.business_date AND
       EXISTS (SELECT 1 FROM pump.days WHERE business_date = OLD.business_date AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', OLD.business_date;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END; $$ LANGUAGE plpgsql;

-- ================================================================ v3.5: credit transport slips are never locked (any date)
CREATE OR REPLACE FUNCTION pump.guard_locked_day() RETURNS trigger AS $$
DECLARE d DATE; k TEXT;
BEGIN
    IF TG_OP = 'DELETE' THEN d := OLD.business_date; ELSE d := NEW.business_date; END IF;
    IF TG_TABLE_NAME = 'party_txns' THEN
        IF TG_OP = 'DELETE' THEN k := OLD.kind; ELSE k := NEW.kind; END IF;
        IF k IN ('fuel', 'cash_advance') THEN       -- credit transport slips: any date, any day status
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pump.days WHERE business_date = d AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', d;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.business_date <> NEW.business_date AND
       EXISTS (SELECT 1 FROM pump.days WHERE business_date = OLD.business_date AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', OLD.business_date;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END; $$ LANGUAGE plpgsql;

-- ================================================================ v3.7: scanned credit bill pages
CREATE TABLE IF NOT EXISTS pump.scans (
    id          SERIAL PRIMARY KEY,
    created_by  TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status      TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','saved','discarded')),
    party_id    INTEGER REFERENCES pump.parties(id),
    written_party TEXT NOT NULL DEFAULT '',
    bill_no     TEXT NOT NULL DEFAULT '',
    photo_path  TEXT NOT NULL DEFAULT '',
    raw         JSONB,
    saved_count INTEGER NOT NULL DEFAULT 0,
    saved_total NUMERIC(14,2)
);
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS scan_id INTEGER;

-- v3.8: several pages of one transporter scanned and saved together
CREATE TABLE IF NOT EXISTS pump.scan_batches (
    id          SERIAL PRIMARY KEY,
    created_by  TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status      TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','saved','discarded')),
    party_id    INTEGER REFERENCES pump.parties(id),
    saved_count INTEGER NOT NULL DEFAULT 0,
    saved_total NUMERIC(14,2)
);
ALTER TABLE pump.scans ADD COLUMN IF NOT EXISTS batch_id INTEGER REFERENCES pump.scan_batches(id);

-- v3.10: bill messages for transporters (date + total of each bill → WhatsApp message)
CREATE TABLE IF NOT EXISTS pump.msg_batches (
    id         SERIAL PRIMARY KEY,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    party_id   INTEGER REFERENCES pump.parties(id),
    sent_text  TEXT
);
CREATE TABLE IF NOT EXISTS pump.msg_bills (
    id         SERIAL PRIMARY KEY,
    batch_id   INTEGER NOT NULL REFERENCES pump.msg_batches(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    photo_path TEXT NOT NULL DEFAULT '',
    raw        JSONB
);

-- v3.14: WhatsApp assistant + scheduler
CREATE TABLE IF NOT EXISTS pump.wa_sessions (
    phone      TEXT PRIMARY KEY,
    last_in    TIMESTAMPTZ,
    state      JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE TABLE IF NOT EXISTS pump.wa_seen (
    msg_id TEXT PRIMARY KEY,
    at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS pump.wa_outbox (
    id         SERIAL PRIMARY KEY,
    phone      TEXT NOT NULL,
    text       TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at    TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS pump.wa_jobs (
    id         SERIAL PRIMARY KEY,
    phone      TEXT NOT NULL,
    kind       TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    data       JSONB NOT NULL DEFAULT '{}'::jsonb,
    results    JSONB NOT NULL DEFAULT '{}'::jsonb,
    finished   BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS pump.job_runs (
    job      TEXT NOT NULL,
    run_key  TEXT NOT NULL,
    at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (job, run_key)
);
ALTER TABLE pump.wa_sessions ADD COLUMN IF NOT EXISTS joined_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS pump.wa_log (
    id     BIGSERIAL PRIMARY KEY,
    at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind   TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

-- v3.19: scanned daily closing pages
CREATE TABLE IF NOT EXISTS pump.closing_scans (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    status        TEXT NOT NULL DEFAULT 'review' CHECK (status IN ('review','saved','discarded')),
    photo_path    TEXT NOT NULL DEFAULT '',
    raw           JSONB,
    result        JSONB
);
ALTER TABLE pump.closing_scans ADD COLUMN IF NOT EXISTS img TEXT;
ALTER TABLE pump.closing_scans ADD COLUMN IF NOT EXISTS parts JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE pump.closing_scans ADD COLUMN IF NOT EXISTS error TEXT;
ALTER TABLE pump.closing_scans DROP CONSTRAINT IF EXISTS closing_scans_status_check;
ALTER TABLE pump.closing_scans ADD CONSTRAINT closing_scans_status_check CHECK (status IN ('reading','failed','review','saved','discarded'));
CREATE TABLE IF NOT EXISTS pump.wa_bill_photos (
    id         SERIAL PRIMARY KEY,
    phone      TEXT NOT NULL,
    media_id   TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    raw        JSONB,
    error      TEXT,
    used       BOOLEAN NOT NULL DEFAULT FALSE
);

-- v3.26: the owner's Tally workbook, kept in the website (every version kept)
CREATE TABLE IF NOT EXISTS pump.tally_books (
    id         SERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by TEXT,
    note       TEXT NOT NULL DEFAULT '',
    data       BYTEA NOT NULL
);
CREATE TABLE IF NOT EXISTS pump.tally_names (
    kind       TEXT NOT NULL,            -- party | mode | expense | item | meter
    site_name  TEXT NOT NULL,
    tally_name TEXT NOT NULL,
    PRIMARY KEY (kind, site_name)
);

-- v3.26: Tally Cloud jobs run by the GitHub Actions agent (PIN kept only until the agent reads it, max 10 minutes)
CREATE TABLE IF NOT EXISTS pump.tally_jobs (
    id         SERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    phone      TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('import','ledger')),
    params     JSONB NOT NULL DEFAULT '{}'::jsonb,
    state      TEXT NOT NULL DEFAULT 'starting',
    waiting    TEXT,                          -- pin | company | NULL
    answer     TEXT,                          -- the owner's reply (PIN is deleted as soon as it is read)
    answered_at TIMESTAMPTZ,
    log        JSONB NOT NULL DEFAULT '[]'::jsonb
);

-- v3.29: a bill scan belongs to the date selected on Credit Transport (the dates on the slips are not used)
ALTER TABLE pump.scan_batches ADD COLUMN IF NOT EXISTS business_date DATE;

-- v3.30: live Tally sessions driven step by step from WhatsApp
ALTER TABLE pump.tally_jobs DROP CONSTRAINT IF EXISTS tally_jobs_kind_check;
ALTER TABLE pump.tally_jobs ADD CONSTRAINT tally_jobs_kind_check CHECK (kind IN ('import','ledger','live'));

-- v3.31: a party's account = its entries + what Daily Closing says it took (owner, 09 Dec).
-- For each day a transporter's credit total is entered in Daily Closing, the difference from its slip entries
-- (all of it when no slips were entered) is a line "From Daily Closing" — so the account matches the day's books.
DROP VIEW IF EXISTS pump.party_lines;
CREATE VIEW pump.party_lines AS
SELECT id, party_id, business_date, kind, fuel_code, lube_product_id, qty, rate, debit, credit, pay_mode, reference, vehicle_no, challan_no, slip_no, receipt_no, remarks, created_by, created_at, edited_by, edited_at, voided, void_reason, voided_by, voided_at, is_legacy, cash_taken, sl_no, pay_for, corrected_from, scan_id, FALSE AS from_closing FROM pump.party_txns
UNION ALL
SELECT NULL::int, dc.party_id, dc.business_date, 'closing_credit', 'HSD', NULL::int,
       ROUND((dc.amount - COALESCE(sl.amt, 0)) / NULLIF(r.rate, 0), 2), COALESCE(r.rate, 0),
       GREATEST(dc.amount - COALESCE(sl.amt, 0), 0), GREATEST(COALESCE(sl.amt, 0) - dc.amount, 0),
       NULL, '', '', '', '', NULL,
       CASE WHEN COALESCE(sl.amt, 0) = 0 THEN 'Daily Closing credit ₹' || dc.amount::text
            ELSE 'Daily Closing credit ₹' || dc.amount::text || ' − slips ₹' || sl.amt::text END,
       dc.updated_by, dc.updated_at, NULL, NULL, FALSE, NULL, NULL, NULL, FALSE, 0, NULL, NULL, NULL, NULL, TRUE
FROM pump.day_credit dc
LEFT JOIN (SELECT party_id, business_date, SUM(debit) AS amt FROM pump.party_txns
           WHERE NOT voided AND kind IN ('fuel','cash_advance') GROUP BY party_id, business_date) sl
       ON sl.party_id = dc.party_id AND sl.business_date = dc.business_date
LEFT JOIN LATERAL (SELECT rate FROM pump.fuel_rates fr WHERE fr.fuel_code = 'HSD' AND fr.rate > 0
                   ORDER BY (fr.effective_from <= dc.business_date) DESC,
                            CASE WHEN fr.effective_from <= dc.business_date THEN fr.effective_from END DESC,
                            fr.effective_from ASC LIMIT 1) r ON TRUE
WHERE dc.amount <> COALESCE(sl.amt, 0);

-- order of party payments inside one day (Daily Closing → Payments received; drag / swap)
ALTER TABLE pump.party_txns ADD COLUMN IF NOT EXISTS day_order INTEGER;

-- Bill Message history (WhatsApp + website): dates, order, corrections, photos
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'web';
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS start_date DATE;
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS end_date DATE;
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS serial BOOLEAN;
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS total NUMERIC(14,2);
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;
ALTER TABLE pump.msg_batches ADD COLUMN IF NOT EXISTS log JSONB NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS page_no INTEGER;
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS bill_date DATE;
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS read_total NUMERIC(14,2);
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS final_total NUMERIC(14,2);
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS corrected TEXT;
ALTER TABLE pump.msg_bills ADD COLUMN IF NOT EXISTS media_id TEXT;
ALTER TABLE pump.wa_bill_photos ADD COLUMN IF NOT EXISTS photo_path TEXT NOT NULL DEFAULT '';

-- a bill photo is saved the moment it arrives (its own transaction) — a slow read can never lose it
ALTER TABLE pump.wa_bill_photos ADD COLUMN IF NOT EXISTS msg_id TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS wa_bill_photos_msg ON pump.wa_bill_photos (msg_id) WHERE msg_id IS NOT NULL;

-- Fleet (master site only): the petrol pumps that run this software on their own Vercel + Supabase
CREATE TABLE IF NOT EXISTS pump.fleet_pumps (
    id           SERIAL PRIMARY KEY,
    licence_key  TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    tagline      TEXT NOT NULL DEFAULT '',
    place        TEXT NOT NULL DEFAULT '',
    address      TEXT NOT NULL DEFAULT '',
    phone        TEXT NOT NULL DEFAULT '',
    gstin        TEXT NOT NULL DEFAULT '',
    owner_name   TEXT NOT NULL DEFAULT '',
    owner_phone  TEXT NOT NULL DEFAULT '',
    github_repo  TEXT NOT NULL DEFAULT '',          -- owner/repo of the pump's own repository (gets every update)
    existing     BOOLEAN NOT NULL DEFAULT FALSE,   -- already running before it joined the fleet (e.g. Sai Fuel Mart)
    auto_update  BOOLEAN NOT NULL DEFAULT TRUE,
    status       TEXT NOT NULL DEFAULT 'active',    -- active | suspended
    valid_until  DATE,
    features     JSONB NOT NULL DEFAULT '{}'::jsonb,
    message      TEXT NOT NULL DEFAULT '',
    notes        TEXT NOT NULL DEFAULT '',
    secret_key   TEXT NOT NULL DEFAULT '',
    setup_code   TEXT NOT NULL DEFAULT '',
    last_seen    TIMESTAMPTZ,
    last_version TEXT NOT NULL DEFAULT '',
    last_url     TEXT NOT NULL DEFAULT '',
    last_stats   JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS existing BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS kit JSONB NOT NULL DEFAULT '{}'::jsonb;      -- generated secrets
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS wa_owners TEXT NOT NULL DEFAULT '';

-- FleetPump console: launch wizard, keys (encrypted), owner logins, unlock codes
ALTER TABLE pump.users ADD COLUMN IF NOT EXISTS fleet_pump_id INTEGER;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS gmail TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS gmail_pw_enc TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS gmail_done BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS keys_enc TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS vercel_project TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS launch JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS owner_username TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS owner_pw_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS owner_pw_enc TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS plan TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS fee_monthly NUMERIC(12,2) NOT NULL DEFAULT 0;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS last_ping JSONB NOT NULL DEFAULT '{}'::jsonb;
CREATE TABLE IF NOT EXISTS pump.fleet_unlocks (
    id          SERIAL PRIMARY KEY,
    pump_id     INTEGER NOT NULL,
    code_hash   TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ,
    used_by     TEXT,
    reason      TEXT
);
-- FleetPump business: owner accounts (single pump or several pumps), licence renewal codes, invoices
CREATE TABLE IF NOT EXISTS pump.fleet_owners (
    id          SERIAL PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'single' CHECK (kind IN ('single','multi')),
    name        TEXT NOT NULL,
    phone       TEXT NOT NULL DEFAULT '',
    email       TEXT NOT NULL DEFAULT '',
    area        TEXT NOT NULL DEFAULT '',
    address     TEXT NOT NULL DEFAULT '',
    gstin       TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    planned     INTEGER NOT NULL DEFAULT 1,
    username    TEXT NOT NULL DEFAULT '',
    pw_hash     TEXT NOT NULL DEFAULT '',
    pw_enc      TEXT NOT NULL DEFAULT '',
    login_at    TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS owner_id INTEGER;
ALTER TABLE pump.users ADD COLUMN IF NOT EXISTS fleet_owner_id INTEGER;
CREATE TABLE IF NOT EXISTS pump.fleet_renewals (
    id          SERIAL PRIMARY KEY,
    pump_id     INTEGER NOT NULL,
    months      INTEGER NOT NULL DEFAULT 12,
    code_hash   TEXT NOT NULL,
    code_hint   TEXT NOT NULL DEFAULT '',
    invoice_id  INTEGER,
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    used_at     TIMESTAMPTZ,
    used_by     TEXT,
    new_until   DATE
);
CREATE TABLE IF NOT EXISTS pump.fleet_invoices (
    id           SERIAL PRIMARY KEY,
    number       TEXT NOT NULL UNIQUE,
    inv_date     DATE NOT NULL DEFAULT CURRENT_DATE,
    due_date     DATE,
    owner_id     INTEGER,
    bill_to      TEXT NOT NULL DEFAULT 'owner',      -- owner | pump
    bill_name    TEXT NOT NULL,
    bill_address TEXT NOT NULL DEFAULT '',
    bill_phone   TEXT NOT NULL DEFAULT '',
    bill_gstin   TEXT NOT NULL DEFAULT '',
    gst_mode     TEXT NOT NULL DEFAULT 'none',       -- none | cgst_sgst | igst
    gst_rate     NUMERIC(5,2) NOT NULL DEFAULT 0,
    lines        JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{desc, pump_id, qty, rate, discount}]
    subtotal     NUMERIC(14,2) NOT NULL DEFAULT 0,
    discount     NUMERIC(14,2) NOT NULL DEFAULT 0,
    taxable      NUMERIC(14,2) NOT NULL DEFAULT 0,
    gst_amount   NUMERIC(14,2) NOT NULL DEFAULT 0,
    total        NUMERIC(14,2) NOT NULL DEFAULT 0,
    paid         NUMERIC(14,2) NOT NULL DEFAULT 0,
    payments     JSONB NOT NULL DEFAULT '[]'::jsonb,
    renew_months INTEGER NOT NULL DEFAULT 12,
    renewed      BOOLEAN NOT NULL DEFAULT FALSE,
    notes        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'unpaid',     -- unpaid | part | paid | cancelled
    created_by   TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS pump.fleet_key_changes (
    id        SERIAL PRIMARY KEY,
    pump_id   INTEGER NOT NULL,
    by_user   TEXT NOT NULL,
    who       TEXT NOT NULL DEFAULT 'admin',      -- admin | owner
    reason    TEXT NOT NULL DEFAULT '',
    names     TEXT NOT NULL DEFAULT '',
    at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ================================================================ v4.0: accounts & stock books
-- party entries: bowser deliveries, tanker sales and interest are new kinds of debit
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'party_txns_kind_check'
               AND pg_get_constraintdef(oid) NOT LIKE '%interest%') THEN
        ALTER TABLE pump.party_txns DROP CONSTRAINT party_txns_kind_check;
        ALTER TABLE pump.party_txns ADD CONSTRAINT party_txns_kind_check CHECK (kind IN
            ('opening','fuel','lube','cash_advance','payment','discount','adjustment','bowser','tanker_sale','interest'));
    END IF;
END $$;
-- interest on credit: free days and yearly rate per party (0 = no interest)
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS interest_rate NUMERIC(6,2) NOT NULL DEFAULT 0;
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS free_days INTEGER NOT NULL DEFAULT 30;
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS email TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS state_code TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.parties ADD COLUMN IF NOT EXISTS pincode TEXT NOT NULL DEFAULT '';
-- GST on lube
ALTER TABLE pump.lube_products ADD COLUMN IF NOT EXISTS hsn TEXT NOT NULL DEFAULT '27101980';
ALTER TABLE pump.lube_products ADD COLUMN IF NOT EXISTS gst_rate NUMERIC(5,2) NOT NULL DEFAULT 18;
ALTER TABLE pump.lube_products ADD COLUMN IF NOT EXISTS purchase_rate NUMERIC(10,2) NOT NULL DEFAULT 0;
-- VAT on fuel (state VAT; fuel is outside GST)
ALTER TABLE pump.fuels ADD COLUMN IF NOT EXISTS vat_rate NUMERIC(6,2) NOT NULL DEFAULT 0;
ALTER TABLE pump.fuels ADD COLUMN IF NOT EXISTS hsn TEXT NOT NULL DEFAULT '';

-- rows that move counter cash are protected by the locked-day guard; other rows are not
CREATE OR REPLACE FUNCTION pump.guard_counter_day() RETURNS trigger AS $$
DECLARE d DATE; c BOOLEAN;
BEGIN
    IF TG_OP = 'DELETE' THEN d := OLD.business_date; c := OLD.counter; ELSE d := NEW.business_date; c := NEW.counter; END IF;
    IF c AND EXISTS (SELECT 1 FROM pump.days WHERE business_date = d AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', d;
    END IF;
    IF TG_OP = 'UPDATE' AND OLD.counter AND
       EXISTS (SELECT 1 FROM pump.days WHERE business_date = OLD.business_date AND status = 'locked') THEN
        RAISE EXCEPTION 'Day % is locked. Ask the owner to unlock it first.', OLD.business_date;
    END IF;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END; $$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------- vendors & purchase bill book
CREATE TABLE IF NOT EXISTS pump.vendors (
    id         SERIAL PRIMARY KEY,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'Supplier',   -- Oil company | Lube distributor | Supplier | Service
    mobile     TEXT NOT NULL DEFAULT '',
    email      TEXT NOT NULL DEFAULT '',
    address    TEXT NOT NULL DEFAULT '',
    gstin      TEXT NOT NULL DEFAULT '',
    state_code TEXT NOT NULL DEFAULT '',
    pay_days   INTEGER NOT NULL DEFAULT 0,          -- bill due after these many days (0 = on receipt)
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS vendors_name_uniq ON pump.vendors (LOWER(TRIM(name)));

CREATE TABLE IF NOT EXISTS pump.purchase_bills (
    id            SERIAL PRIMARY KEY,
    vendor_id     INTEGER NOT NULL REFERENCES pump.vendors(id),
    business_date DATE NOT NULL,                     -- bill date
    bill_no       TEXT NOT NULL DEFAULT '',
    due_date      DATE,
    lines         JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{type, ref_id, name, hsn, qty, unit, rate, gst_rate, taxable, tax, total}]
    taxable       NUMERIC(14,2) NOT NULL DEFAULT 0,
    tax           NUMERIC(14,2) NOT NULL DEFAULT 0,
    other         NUMERIC(14,2) NOT NULL DEFAULT 0,  -- freight, round off …
    total         NUMERIC(14,2) NOT NULL DEFAULT 0,
    igst          BOOLEAN NOT NULL DEFAULT FALSE,
    fuel_receipt_id INTEGER REFERENCES pump.fuel_receipts(id),
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS purchase_bills_vendor_idx ON pump.purchase_bills (vendor_id, business_date);
CREATE INDEX IF NOT EXISTS purchase_bills_date_idx ON pump.purchase_bills (business_date);
ALTER TABLE pump.lube_moves ADD COLUMN IF NOT EXISTS purchase_bill_id INTEGER;

-- vendor ledger: credit = we owe (bill), debit = we paid. Balance due = SUM(credit - debit)
CREATE TABLE IF NOT EXISTS pump.vendor_txns (
    id            SERIAL PRIMARY KEY,
    vendor_id     INTEGER NOT NULL REFERENCES pump.vendors(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('opening','bill','payment','debit_note','adjustment')),
    bill_id       INTEGER REFERENCES pump.purchase_bills(id),
    debit         NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (debit >= 0),
    credit        NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (credit >= 0),
    pay_mode      TEXT,
    reference     TEXT NOT NULL DEFAULT '',
    remarks       TEXT NOT NULL DEFAULT '',
    counter       BOOLEAN NOT NULL DEFAULT FALSE,    -- paid in cash from the counter (Daily Closing)
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ,
    CHECK (debit = 0 OR credit = 0)
);
CREATE INDEX IF NOT EXISTS vendor_txns_idx ON pump.vendor_txns (vendor_id, business_date, id);
CREATE INDEX IF NOT EXISTS vendor_txns_date_idx ON pump.vendor_txns (business_date) WHERE counter;

-- ---------------------------------------------------------------- warehouse (store items, not lube)
CREATE TABLE IF NOT EXISTS pump.store_locations (
    id     SERIAL PRIMARY KEY,
    name   TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE UNIQUE INDEX IF NOT EXISTS store_locations_name_uniq ON pump.store_locations (LOWER(TRIM(name)));
CREATE TABLE IF NOT EXISTS pump.store_items (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL,
    category      TEXT NOT NULL DEFAULT 'General',
    unit          TEXT NOT NULL DEFAULT 'pcs',
    hsn           TEXT NOT NULL DEFAULT '',
    gst_rate      NUMERIC(5,2) NOT NULL DEFAULT 18,
    purchase_rate NUMERIC(10,2) NOT NULL DEFAULT 0,
    sale_rate     NUMERIC(10,2) NOT NULL DEFAULT 0,
    min_stock     NUMERIC(12,2) NOT NULL DEFAULT 0,
    active        BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE UNIQUE INDEX IF NOT EXISTS store_items_name_uniq ON pump.store_items (LOWER(TRIM(name)));
-- stock at a location = SUM(qty); a transfer is two rows (− from, + to) sharing transfer_id
CREATE TABLE IF NOT EXISTS pump.store_moves (
    id            SERIAL PRIMARY KEY,
    item_id       INTEGER NOT NULL REFERENCES pump.store_items(id),
    location_id   INTEGER NOT NULL REFERENCES pump.store_locations(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('opening','purchase','issue','sale','transfer','count','return')),
    qty           NUMERIC(12,2) NOT NULL,
    rate          NUMERIC(10,2) NOT NULL DEFAULT 0,
    amount        NUMERIC(14,2) NOT NULL DEFAULT 0,
    purchase_bill_id INTEGER,
    transfer_id   TEXT,
    issued_to     TEXT NOT NULL DEFAULT '',
    pay_mode      TEXT,
    counter       BOOLEAN NOT NULL DEFAULT FALSE,    -- cash sale into the counter
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS store_moves_idx ON pump.store_moves (item_id, location_id);
CREATE INDEX IF NOT EXISTS store_moves_date_idx ON pump.store_moves (business_date);

-- ---------------------------------------------------------------- hand loans
CREATE TABLE IF NOT EXISTS pump.hand_loans (
    id         SERIAL PRIMARY KEY,
    name       TEXT NOT NULL,
    mobile     TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS hand_loans_name_uniq ON pump.hand_loans (LOWER(TRIM(name)));
-- given/repaid = money out (they owe more / we owe less); returned/taken = money in. Balance = SUM(out − in): + they owe us
CREATE TABLE IF NOT EXISTS pump.hand_loan_txns (
    id            SERIAL PRIMARY KEY,
    loan_id       INTEGER NOT NULL REFERENCES pump.hand_loans(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('given','returned','taken','repaid')),
    amount        NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    pay_mode      TEXT NOT NULL DEFAULT 'Counter cash',
    counter       BOOLEAN NOT NULL DEFAULT TRUE,
    due_date      DATE,
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS hand_loan_txns_idx ON pump.hand_loan_txns (loan_id, business_date);
CREATE INDEX IF NOT EXISTS hand_loan_txns_date_idx ON pump.hand_loan_txns (business_date);

-- ---------------------------------------------------------------- loyalty
CREATE TABLE IF NOT EXISTS pump.loyalty_members (
    id         SERIAL PRIMARY KEY,
    card_no    TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    mobile     TEXT NOT NULL DEFAULT '',
    vehicle_no TEXT NOT NULL DEFAULT '',
    active     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS loyalty_members_mobile ON pump.loyalty_members (mobile) WHERE mobile <> '';
CREATE TABLE IF NOT EXISTS pump.loyalty_txns (
    id            SERIAL PRIMARY KEY,
    member_id     INTEGER NOT NULL REFERENCES pump.loyalty_members(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('earn','redeem','adjust','expire')),
    fuel_code     TEXT,
    litres        NUMERIC(12,2) NOT NULL DEFAULT 0,
    bill_amount   NUMERIC(14,2) NOT NULL DEFAULT 0,
    points        NUMERIC(12,2) NOT NULL,             -- + earned, − redeemed
    value         NUMERIC(14,2) NOT NULL DEFAULT 0,   -- ₹ given off on a redemption
    counter       BOOLEAN NOT NULL DEFAULT FALSE,     -- the redemption came off counter cash
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS loyalty_txns_idx ON pump.loyalty_txns (member_id, business_date);
CREATE INDEX IF NOT EXISTS loyalty_txns_date_idx ON pump.loyalty_txns (business_date);
INSERT INTO pump.settings (key, value) VALUES
    ('loyalty_points_per_litre', '1'), ('loyalty_point_value', '0.25'), ('loyalty_min_redeem', '100'),
    ('loyalty_on', '1')
ON CONFLICT (key) DO NOTHING;

-- ---------------------------------------------------------------- bowser (mobile diesel tanker of the pump)
CREATE TABLE IF NOT EXISTS pump.bowsers (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    vehicle_no  TEXT NOT NULL DEFAULT '',
    fuel_code   TEXT NOT NULL DEFAULT 'HSD' REFERENCES pump.fuels(code),
    capacity_l  NUMERIC(12,2) NOT NULL DEFAULT 0,
    driver      TEXT NOT NULL DEFAULT '',
    active      BOOLEAN NOT NULL DEFAULT TRUE
);
-- fill = + litres (from a nozzle: already in the meter sale, so its value leaves the counter maths);
-- delivery = − litres to a customer; dip = physical check (litres = measured; the gain/loss is the difference)
CREATE TABLE IF NOT EXISTS pump.bowser_moves (
    id            SERIAL PRIMARY KEY,
    bowser_id     INTEGER NOT NULL REFERENCES pump.bowsers(id),
    business_date DATE NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('opening','fill','delivery','dip')),
    litres        NUMERIC(12,2) NOT NULL,
    rate          NUMERIC(10,2) NOT NULL DEFAULT 0,
    amount        NUMERIC(14,2) NOT NULL DEFAULT 0,
    nozzle_id     INTEGER,
    meter_start   NUMERIC(14,2),
    meter_end     NUMERIC(14,2),
    customer      TEXT NOT NULL DEFAULT '',
    site          TEXT NOT NULL DEFAULT '',
    party_id      INTEGER REFERENCES pump.parties(id),
    party_txn_id  INTEGER REFERENCES pump.party_txns(id),
    pay_mode      TEXT,                               -- Credit | Counter cash | Bank / UPI
    counter       BOOLEAN NOT NULL DEFAULT FALSE,
    book_litres   NUMERIC(12,2),                      -- dip: what the book said
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS bowser_moves_idx ON pump.bowser_moves (bowser_id, business_date, id);
CREATE INDEX IF NOT EXISTS bowser_moves_date_idx ON pump.bowser_moves (business_date);

-- ---------------------------------------------------------------- tanker sale (a load sold direct, tanks untouched)
CREATE TABLE IF NOT EXISTS pump.tanker_sales (
    id            SERIAL PRIMARY KEY,
    business_date DATE NOT NULL,
    bill_no       TEXT NOT NULL UNIQUE,
    party_id      INTEGER REFERENCES pump.parties(id),
    customer      TEXT NOT NULL DEFAULT '',
    customer_gstin TEXT NOT NULL DEFAULT '',
    customer_address TEXT NOT NULL DEFAULT '',
    fuel_code     TEXT NOT NULL REFERENCES pump.fuels(code),
    vehicle_no    TEXT NOT NULL DEFAULT '',
    driver        TEXT NOT NULL DEFAULT '',
    litres        NUMERIC(12,2) NOT NULL CHECK (litres > 0),   -- loaded / billed
    delivered_l   NUMERIC(12,2),                                -- measured at the customer
    density_load  NUMERIC(8,2), temp_load NUMERIC(6,2),
    density_drop  NUMERIC(8,2), temp_drop NUMERIC(6,2),
    rate          NUMERIC(10,2) NOT NULL,
    freight       NUMERIC(14,2) NOT NULL DEFAULT 0,
    amount        NUMERIC(14,2) NOT NULL,                       -- litres × rate + freight
    cost_rate     NUMERIC(10,2) NOT NULL DEFAULT 0,             -- purchase rate per litre (for margin)
    purchase_bill_id INTEGER REFERENCES pump.purchase_bills(id),
    pay_mode      TEXT NOT NULL DEFAULT 'Credit',               -- Credit | Counter cash | Bank / UPI
    counter       BOOLEAN NOT NULL DEFAULT FALSE,
    party_txn_id  INTEGER REFERENCES pump.party_txns(id),
    from_place    TEXT NOT NULL DEFAULT '', to_place TEXT NOT NULL DEFAULT '',
    distance_km   INTEGER NOT NULL DEFAULT 0,
    remarks       TEXT NOT NULL DEFAULT '',
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    voided        BOOLEAN NOT NULL DEFAULT FALSE,
    void_reason   TEXT, voided_by TEXT, voided_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS tanker_sales_date_idx ON pump.tanker_sales (business_date);

-- ---------------------------------------------------------------- e-way bill register
CREATE TABLE IF NOT EXISTS pump.eway_bills (
    id            SERIAL PRIMARY KEY,
    source        TEXT NOT NULL DEFAULT 'manual',               -- tanker_sale | purchase | manual
    source_id     INTEGER,
    doc_type      TEXT NOT NULL DEFAULT 'INV',
    doc_no        TEXT NOT NULL,
    doc_date      DATE NOT NULL,
    supply_type   TEXT NOT NULL DEFAULT 'O',                    -- O outward | I inward
    to_name       TEXT NOT NULL DEFAULT '', to_gstin TEXT NOT NULL DEFAULT 'URP',
    to_address    TEXT NOT NULL DEFAULT '', to_place TEXT NOT NULL DEFAULT '',
    to_pincode    TEXT NOT NULL DEFAULT '', to_state TEXT NOT NULL DEFAULT '',
    item_name     TEXT NOT NULL DEFAULT '', hsn TEXT NOT NULL DEFAULT '',
    qty           NUMERIC(12,2) NOT NULL DEFAULT 0, unit TEXT NOT NULL DEFAULT 'LTR',
    taxable       NUMERIC(14,2) NOT NULL DEFAULT 0,
    gst_rate      NUMERIC(5,2) NOT NULL DEFAULT 0,
    igst          BOOLEAN NOT NULL DEFAULT FALSE,
    total         NUMERIC(14,2) NOT NULL DEFAULT 0,
    vehicle_no    TEXT NOT NULL DEFAULT '',
    distance_km   INTEGER NOT NULL DEFAULT 0,
    transporter   TEXT NOT NULL DEFAULT '', transporter_id TEXT NOT NULL DEFAULT '',
    ewb_no        TEXT NOT NULL DEFAULT '',                     -- written back after generating on the portal
    ewb_date      TIMESTAMPTZ, valid_until TIMESTAMPTZ,
    status        TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','generated','cancelled')),
    created_by    TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS eway_bills_date_idx ON pump.eway_bills (doc_date);

-- ---------------------------------------------------------------- bank statements & POS settlement
CREATE TABLE IF NOT EXISTS pump.bank_accounts (
    id        SERIAL PRIMARY KEY,
    name      TEXT NOT NULL,                     -- e.g. SBI current a/c
    acc_last4 TEXT NOT NULL DEFAULT '',
    active    BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS pump.bank_uploads (
    id         SERIAL PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES pump.bank_accounts(id),
    file_name  TEXT NOT NULL DEFAULT '',
    rows       INTEGER NOT NULL DEFAULT 0,
    date_from  DATE, date_to DATE,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- one statement line; match_kind says what it was matched to
CREATE TABLE IF NOT EXISTS pump.bank_lines (
    id          SERIAL PRIMARY KEY,
    account_id  INTEGER NOT NULL REFERENCES pump.bank_accounts(id),
    upload_id   INTEGER REFERENCES pump.bank_uploads(id),
    txn_date    DATE NOT NULL,
    narration   TEXT NOT NULL DEFAULT '',
    reference   TEXT NOT NULL DEFAULT '',
    debit       NUMERIC(14,2) NOT NULL DEFAULT 0,
    credit      NUMERIC(14,2) NOT NULL DEFAULT 0,
    balance     NUMERIC(16,2),
    fingerprint TEXT NOT NULL,
    match_kind  TEXT,            -- collection | party_payment | vendor_payment | cash_deposit | charges | other
    match_ref   TEXT,            -- e.g. "2026-12-14:PhonePe", party_txn id, vendor_txn id
    match_note  TEXT NOT NULL DEFAULT '',
    matched_by  TEXT, matched_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS bank_lines_fp ON pump.bank_lines (account_id, fingerprint);
CREATE INDEX IF NOT EXISTS bank_lines_date_idx ON pump.bank_lines (account_id, txn_date);
-- which bank account each digital mode settles into, and after how many days
ALTER TABLE pump.collection_modes ADD COLUMN IF NOT EXISTS settle_days INTEGER NOT NULL DEFAULT 1;
ALTER TABLE pump.collection_modes ADD COLUMN IF NOT EXISTS match_words TEXT NOT NULL DEFAULT '';

-- ---------------------------------------------------------------- notifications (SMS / e-mail / WhatsApp)
CREATE TABLE IF NOT EXISTS pump.notify_log (
    id        BIGSERIAL PRIMARY KEY,
    at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    channel   TEXT NOT NULL,               -- sms | email | whatsapp
    to_addr   TEXT NOT NULL,
    subject   TEXT NOT NULL DEFAULT '',
    body      TEXT NOT NULL DEFAULT '',
    event     TEXT NOT NULL DEFAULT '',
    ok        BOOLEAN NOT NULL DEFAULT FALSE,
    error     TEXT NOT NULL DEFAULT '',
    by_user   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS notify_log_at_idx ON pump.notify_log (at DESC);
INSERT INTO pump.settings (key, value) VALUES
    ('notify_payment_receipt', 'whatsapp'), ('notify_low_stock', ''), ('notify_owner_email', ''),
    ('notify_owner_mobile', ''), ('station_state_code', ''), ('station_pincode', ''), ('station_place', '')
ON CONFLICT (key) DO NOTHING;

-- ---------------------------------------------------------------- saved custom reports
CREATE TABLE IF NOT EXISTS pump.saved_reports (
    id         SERIAL PRIMARY KEY,
    name       TEXT NOT NULL,
    spec       JSONB NOT NULL,
    created_by TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------- guards
DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['vendor_txns','store_moves','hand_loan_txns','loyalty_txns','bowser_moves','tanker_sales']
    LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON pump.%I', t || '_counterguard', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE INSERT OR UPDATE OR DELETE ON pump.%I
                        FOR EACH ROW EXECUTE FUNCTION pump.guard_counter_day()', t || '_counterguard', t);
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON pump.%I', t || '_nodelete', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE DELETE ON pump.%I
                        FOR EACH ROW EXECUTE FUNCTION pump.forbid_change()', t || '_nodelete', t);
    END LOOP;
END $$;
DROP TRIGGER IF EXISTS purchase_bills_nodelete ON pump.purchase_bills;
CREATE TRIGGER purchase_bills_nodelete BEFORE DELETE ON pump.purchase_bills
    FOR EACH ROW EXECUTE FUNCTION pump.forbid_change();

-- ================================================================ v4.1: digital receipts reconcile
-- which day's digital collection a bank credit paid (a credit may pay several days, a day may come in several credits)
CREATE TABLE IF NOT EXISTS pump.bank_col_links (
    id            SERIAL PRIMARY KEY,
    line_id       INTEGER NOT NULL REFERENCES pump.bank_lines(id) ON DELETE CASCADE,
    business_date DATE NOT NULL,
    mode_id       INTEGER NOT NULL,
    amount        NUMERIC(14,2) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS bank_col_links_day ON pump.bank_col_links (business_date, mode_id);
CREATE INDEX IF NOT EXISTS bank_col_links_line ON pump.bank_col_links (line_id);
-- bank: the mode's money comes into the bank account; oil: adjusted in the oil company (HPCL) account; none: not tracked
ALTER TABLE pump.collection_modes ADD COLUMN IF NOT EXISTS settle_to TEXT NOT NULL DEFAULT 'bank';
ALTER TABLE pump.collection_modes ADD COLUMN IF NOT EXISTS fee_pct NUMERIC(5,2) NOT NULL DEFAULT 0;
-- old single-day matches made before v4.1 get a link row
INSERT INTO pump.bank_col_links (line_id, business_date, mode_id, amount)
SELECT l.id, split_part(l.match_ref, ':', 2)::date, split_part(l.match_ref, ':', 3)::int, l.credit
FROM pump.bank_lines l
WHERE l.match_kind = 'collection' AND l.match_ref ~ '^col:\d{4}-\d{2}-\d{2}:\d+$'
  AND NOT EXISTS (SELECT 1 FROM pump.bank_col_links k WHERE k.line_id = l.id);
UPDATE pump.bank_lines SET match_ref = 'col:' || id
WHERE match_kind = 'collection' AND match_ref ~ '^col:\d{4}-\d{2}-\d{2}:\d+$';

-- ================================================================ v4.2: one connected stock & fuel chain
-- lube is warehouse stock too: every lube move happens at a place; Daily Closing lube sales leave the sales counter
INSERT INTO pump.store_locations (name)
SELECT 'Sales counter' WHERE NOT EXISTS (SELECT 1 FROM pump.store_locations);
ALTER TABLE pump.lube_moves ADD COLUMN IF NOT EXISTS location_id INTEGER;
ALTER TABLE pump.lube_moves ADD COLUMN IF NOT EXISTS transfer_id TEXT;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'lube_moves_kind_check'
               AND pg_get_constraintdef(oid) NOT LIKE '%transfer%') THEN
        ALTER TABLE pump.lube_moves DROP CONSTRAINT lube_moves_kind_check;
        ALTER TABLE pump.lube_moves ADD CONSTRAINT lube_moves_kind_check
            CHECK (kind IN ('opening','purchase','sale','return','adjust','transfer'));
    END IF;
END $$;
INSERT INTO pump.settings (key, value)
SELECT 'lube_counter_location', (SELECT MIN(id) FROM pump.store_locations)::text
ON CONFLICT (key) DO NOTHING;
-- backfill old rows without tripping the locked-day guard (only the place is filled in; nothing else changes)
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pump.lube_moves WHERE location_id IS NULL) THEN
        ALTER TABLE pump.lube_moves DISABLE TRIGGER lube_moves_lockguard;
        UPDATE pump.lube_moves SET location_id = (SELECT value::int FROM pump.settings WHERE key='lube_counter_location')
        WHERE location_id IS NULL;
        ALTER TABLE pump.lube_moves ENABLE TRIGGER lube_moves_lockguard;
    END IF;
END $$;
CREATE OR REPLACE FUNCTION pump.lube_default_place() RETURNS trigger AS $$
BEGIN
    IF NEW.location_id IS NULL THEN
        NEW.location_id := (SELECT NULLIF(value,'')::int FROM pump.settings WHERE key='lube_counter_location');
    END IF;
    RETURN NEW;
END; $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS lube_moves_place ON pump.lube_moves;
CREATE TRIGGER lube_moves_place BEFORE INSERT ON pump.lube_moves FOR EACH ROW EXECUTE FUNCTION pump.lube_default_place();

-- fuel chain: oil company bill → tank (tanker receipt) | bowser | straight to a customer (tanker sale)
ALTER TABLE pump.purchase_bills ADD COLUMN IF NOT EXISTS receipt_group TEXT;
ALTER TABLE pump.bowser_moves ADD COLUMN IF NOT EXISTS fill_source TEXT NOT NULL DEFAULT 'nozzle';   -- nozzle | depot
ALTER TABLE pump.bowser_moves ADD COLUMN IF NOT EXISTS purchase_bill_id INTEGER;
ALTER TABLE pump.bowser_moves ADD COLUMN IF NOT EXISTS tanker_sale_id INTEGER;
ALTER TABLE pump.tanker_sales ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'depot';            -- depot | bowser
ALTER TABLE pump.tanker_sales ADD COLUMN IF NOT EXISTS bowser_id INTEGER REFERENCES pump.bowsers(id);
ALTER TABLE pump.tanker_sales ADD COLUMN IF NOT EXISTS site TEXT NOT NULL DEFAULT '';
INSERT INTO pump.settings (key, value) VALUES ('auto_purchase_bill', '1') ON CONFLICT (key) DO NOTHING;

-- ===================== v4.3 sign-up and password-help requests =====================
-- Anyone can ask for an account (or for password help) from the sign-in page; the owner approves it in Users.
CREATE TABLE IF NOT EXISTS pump.access_requests (
    id            SERIAL PRIMARY KEY,
    kind          TEXT NOT NULL DEFAULT 'signup' CHECK (kind IN ('signup','reset')),
    full_name     TEXT NOT NULL DEFAULT '',
    username      TEXT NOT NULL DEFAULT '',
    phone         TEXT NOT NULL DEFAULT '',
    email         TEXT NOT NULL DEFAULT '',
    role_wanted   TEXT NOT NULL DEFAULT 'operator',
    pump_name     TEXT NOT NULL DEFAULT '',
    city          TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected','done')),
    decided_by    TEXT NOT NULL DEFAULT '',
    decided_at    TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS access_requests_pending ON pump.access_requests (status, created_at);

-- ===================== v4.5 FleetPump billing: pricing plans (settings key fleet_pricing), per-pump billing, free pumps
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_plan TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_cycle TEXT NOT NULL DEFAULT 'yearly';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_start DATE;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_free BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_free_note TEXT NOT NULL DEFAULT '';
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_price NUMERIC(12,2) NOT NULL DEFAULT 0;   -- 0 = price from the plan
ALTER TABLE pump.fleet_pumps ADD COLUMN IF NOT EXISTS bill_gst BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE pump.fleet_invoices ADD COLUMN IF NOT EXISTS share_token TEXT NOT NULL DEFAULT '';
-- Sai Fuel Mart is BR LABS' own pump: free, once (the owner can change it later).
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pump.settings WHERE key='fleet_free_seeded') THEN
        UPDATE pump.fleet_pumps SET bill_free=TRUE, bill_free_note='Our own pump (BR LABS)' WHERE name ILIKE '%sai fuel%';
        INSERT INTO pump.settings (key, value) VALUES ('fleet_free_seeded', '1');
    END IF;
END $$;
