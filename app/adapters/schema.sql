PRAGMA foreign_keys = ON;

CREATE TABLE vendors (
  vendor_id   TEXT PRIMARY KEY,
  legal_name  TEXT NOT NULL UNIQUE,
  kind        TEXT NOT NULL DEFAULT 'B2B' CHECK (kind IN ('B2B','UTILITY')),
  cuit        TEXT UNIQUE CHECK (cuit IS NULL OR (length(cuit) = 11 AND cuit NOT GLOB '*[^0-9]*'))
);

CREATE TABLE vendor_accounts (
  account_id   TEXT PRIMARY KEY,
  vendor_id    TEXT NOT NULL,
  cbu          TEXT NOT NULL CHECK (length(cbu) = 22 AND cbu NOT GLOB '*[^0-9]*'),
  is_verified  INTEGER NOT NULL CHECK (is_verified IN (0, 1)),
  UNIQUE (vendor_id, cbu)
);
CREATE INDEX ix_vendor_accounts_vendor ON vendor_accounts (vendor_id, is_verified);

CREATE TABLE purchase_orders (
  po_number     TEXT PRIMARY KEY,
  vendor_id     TEXT NOT NULL,
  amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
  currency      TEXT NOT NULL CHECK (length(currency) = 3),
  status        TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED'))
);

CREATE TABLE invoices (
  invoice_id             TEXT PRIMARY KEY,
  vendor_id              TEXT NOT NULL,
  vendor_invoice_number  TEXT,
  po_number              TEXT REFERENCES purchase_orders (po_number),
  amount_cents           INTEGER NOT NULL CHECK (amount_cents > 0),
  currency               TEXT NOT NULL CHECK (length(currency) = 3),
  raw_text               TEXT,
  status                 TEXT NOT NULL DEFAULT 'RECEIVED'
                         CHECK (status IN ('RECEIVED','PAID','PENDING_HUMAN_INPUT','IN_REVIEW')),
  review_reason          TEXT,
  review_payload         TEXT CHECK (review_payload IS NULL OR json_valid(review_payload)),
  updated_at             TEXT NOT NULL,
  kind                   TEXT NOT NULL DEFAULT 'B2B' CHECK (kind IN ('B2B','UTILITY')),
  UNIQUE (vendor_id, vendor_invoice_number)
);

CREATE TABLE utility_bills (
  invoice_id           TEXT PRIMARY KEY REFERENCES invoices (invoice_id),
  customer_ref         TEXT NOT NULL,
  billing_period       TEXT NOT NULL,
  due_date_1           TEXT NOT NULL,
  due_date_2           TEXT,
  amount_due_2_cents   INTEGER CHECK (amount_due_2_cents IS NULL OR amount_due_2_cents > 0),
  CHECK ((due_date_2 IS NULL) = (amount_due_2_cents IS NULL))
);

CREATE TABLE biller_enrollments (
  enrollment_id          TEXT PRIMARY KEY,
  vendor_id              TEXT NOT NULL REFERENCES vendors (vendor_id),
  customer_ref           TEXT NOT NULL,
  reference_amount_cents INTEGER NOT NULL CHECK (reference_amount_cents > 0),
  currency               TEXT NOT NULL CHECK (length(currency) = 3),
  is_verified            INTEGER NOT NULL CHECK (is_verified IN (0, 1)),
  created_at             TEXT NOT NULL,
  UNIQUE (vendor_id, customer_ref)
);
CREATE INDEX ix_biller_enrollments_vendor ON biller_enrollments (vendor_id, is_verified);

CREATE TABLE payments (
  payment_id           TEXT PRIMARY KEY,
  idempotency_key      TEXT NOT NULL UNIQUE,
  request_fingerprint  TEXT NOT NULL,
  invoice_id           TEXT NOT NULL UNIQUE REFERENCES invoices (invoice_id),
  account_id           TEXT REFERENCES vendor_accounts (account_id),
  enrollment_id        TEXT REFERENCES biller_enrollments (enrollment_id),
  amount_cents         INTEGER NOT NULL CHECK (amount_cents > 0),
  currency             TEXT NOT NULL CHECK (length(currency) = 3),
  run_id               TEXT,
  created_at           TEXT NOT NULL,
  CHECK ((account_id IS NULL) <> (enrollment_id IS NULL))
);

CREATE TABLE ledger_entries (
  entry_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  payment_id    TEXT NOT NULL REFERENCES payments (payment_id),
  account_code  TEXT NOT NULL CHECK (account_code IN ('ACCOUNTS_PAYABLE', 'CASH')),
  direction     TEXT NOT NULL CHECK (direction IN ('DEBIT', 'CREDIT')),
  amount_cents  INTEGER NOT NULL CHECK (amount_cents > 0),
  currency      TEXT NOT NULL CHECK (length(currency) = 3),
  created_at    TEXT NOT NULL,
  UNIQUE (payment_id, direction)
);

CREATE TABLE agent_audit_log (
  run_id       TEXT NOT NULL,
  step         INTEGER NOT NULL CHECK (step >= 1),
  invoice_id   TEXT NOT NULL,
  tool_name    TEXT NOT NULL,
  tool_input   TEXT NOT NULL CHECK (json_valid(tool_input)),
  tool_output  TEXT NOT NULL CHECK (json_valid(tool_output)),
  reasoning    TEXT NOT NULL,
  outcome      TEXT NOT NULL CHECK (outcome IN ('OK','ERROR','BLOCKED','REPLAYED','SKIPPED','FAILSAFE')),
  created_at   TEXT NOT NULL,
  PRIMARY KEY (run_id, step)
);
CREATE INDEX ix_audit_invoice ON agent_audit_log (invoice_id, created_at, run_id, step);

CREATE TABLE document_intake (
  intake_id     TEXT PRIMARY KEY,
  sha256        TEXT NOT NULL CHECK (length(sha256) = 64),
  filename      TEXT NOT NULL,
  size_bytes    INTEGER NOT NULL CHECK (size_bytes >= 0),
  backend       TEXT NOT NULL,
  outcome       TEXT NOT NULL CHECK (outcome IN ('ACCEPTED', 'ACCEPTED_FOR_REVIEW', 'REJECTED')),
  reason_codes  TEXT NOT NULL CHECK (json_valid(reason_codes)),
  extraction    TEXT CHECK (extraction IS NULL OR json_valid(extraction)),
  invoice_id    TEXT UNIQUE REFERENCES invoices (invoice_id),
  tokens        INTEGER NOT NULL CHECK (tokens >= 0),
  created_at    TEXT NOT NULL,
  failure_cause TEXT CHECK (failure_cause IS NULL OR length(failure_cause) <= 80)
);
CREATE UNIQUE INDEX ux_intake_final_sha ON document_intake (sha256)
  WHERE NOT (outcome = 'REJECTED' AND reason_codes = '["EXTRACTION_FAILED"]');
CREATE INDEX ix_intake_invoice ON document_intake (invoice_id);

CREATE TRIGGER ledger_no_update   BEFORE UPDATE ON ledger_entries  BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END;
CREATE TRIGGER ledger_no_delete   BEFORE DELETE ON ledger_entries  BEGIN SELECT RAISE(ABORT, 'ledger_entries is append-only'); END;
CREATE TRIGGER audit_no_update    BEFORE UPDATE ON agent_audit_log BEGIN SELECT RAISE(ABORT, 'agent_audit_log is append-only'); END;
CREATE TRIGGER audit_no_delete    BEFORE DELETE ON agent_audit_log BEGIN SELECT RAISE(ABORT, 'agent_audit_log is append-only'); END;
CREATE TRIGGER payments_no_update BEFORE UPDATE ON payments        BEGIN SELECT RAISE(ABORT, 'payments is immutable'); END;
CREATE TRIGGER payments_no_delete BEFORE DELETE ON payments        BEGIN SELECT RAISE(ABORT, 'payments is immutable'); END;
CREATE TRIGGER intake_no_update   BEFORE UPDATE ON document_intake BEGIN SELECT RAISE(ABORT, 'document_intake is immutable'); END;
CREATE TRIGGER intake_no_delete   BEFORE DELETE ON document_intake BEGIN SELECT RAISE(ABORT, 'document_intake is immutable'); END;

CREATE TABLE operating_accounts (
  currency              TEXT PRIMARY KEY CHECK (length(currency) = 3),
  opening_balance_cents INTEGER NOT NULL CHECK (opening_balance_cents >= 0),
  created_at            TEXT NOT NULL
);

CREATE TRIGGER operating_accounts_no_update BEFORE UPDATE ON operating_accounts
BEGIN SELECT RAISE(ABORT, 'operating_accounts is immutable'); END;

CREATE TRIGGER operating_accounts_no_delete BEFORE DELETE ON operating_accounts
BEGIN SELECT RAISE(ABORT, 'operating_accounts is immutable'); END;
