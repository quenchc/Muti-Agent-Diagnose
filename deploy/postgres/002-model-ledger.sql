BEGIN;

CREATE TABLE IF NOT EXISTS model_price (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    model text NOT NULL,
    source_url text NOT NULL CHECK (source_url LIKE 'https://%'),
    effective_from timestamptz NOT NULL,
    effective_until timestamptz CHECK (effective_until > effective_from),
    peak_cached numeric(18,6) NOT NULL CHECK (peak_cached >= 0 AND peak_cached < 'Infinity'),
    peak_uncached numeric(18,6) NOT NULL CHECK (peak_uncached >= peak_cached AND peak_uncached < 'Infinity'),
    peak_output numeric(18,6) NOT NULL CHECK (peak_output >= 0 AND peak_output < 'Infinity'),
    off_peak_cached numeric(18,6) NOT NULL CHECK (off_peak_cached BETWEEN 0 AND peak_cached),
    off_peak_uncached numeric(18,6) NOT NULL CHECK (off_peak_uncached BETWEEN off_peak_cached AND peak_uncached),
    off_peak_output numeric(18,6) NOT NULL CHECK (off_peak_output BETWEEN 0 AND peak_output),
    UNIQUE (model, effective_from)
);

CREATE TABLE IF NOT EXISTS model_call_ledger (
    call_id uuid NOT NULL,
    attempt smallint NOT NULL CHECK (attempt BETWEEN 1 AND 3),
    task_or_batch_id text NOT NULL CHECK (task_or_batch_id <> ''),
    scope text NOT NULL CHECK (scope IN ('diagnosis', 'question', 'evaluation')),
    price_id bigint NOT NULL REFERENCES model_price (id),
    dispatch_intended_at timestamptz NOT NULL,
    month date NOT NULL CHECK (extract(day from month) = 1),
    reserved numeric(28,12) NOT NULL CHECK (reserved >= 0 AND reserved < 'Infinity'),
    actual numeric(28,12) CHECK (actual >= 0 AND actual < 'Infinity'),
    status text NOT NULL CHECK (status IN (
        'in_flight', 'awaiting_receipt', 'unknown', 'awaiting_reconciliation', 'settled'
    )),
    outcome text,
    retryable boolean NOT NULL DEFAULT false,
    provider_response_id text,
    usage jsonb,
    settlement_evidence text,
    PRIMARY KEY (call_id, attempt),
    CHECK ((status = 'settled') = (actual IS NOT NULL)),
    CHECK ((status = 'settled') = (settlement_evidence IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS model_call_month_idx ON model_call_ledger (month);
CREATE INDEX IF NOT EXISTS model_call_scope_idx ON model_call_ledger (scope, task_or_batch_id);
CREATE INDEX IF NOT EXISTS model_call_pending_idx ON model_call_ledger (dispatch_intended_at)
    WHERE status IN ('in_flight', 'awaiting_receipt');

COMMIT;
