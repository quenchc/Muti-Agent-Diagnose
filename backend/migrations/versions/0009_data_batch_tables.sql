CREATE TABLE data_batch (
    batch_id text PRIMARY KEY,
    title text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('ordinary', 'anomaly')),
    business_as_of date NOT NULL,
    restricted boolean NOT NULL,
    delivery_batch_id text REFERENCES delivery_stat_batch (batch_id),
    published_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE data_batch_project (
    batch_id text NOT NULL REFERENCES data_batch (batch_id) DEFERRABLE INITIALLY DEFERRED,
    project_code text NOT NULL REFERENCES project (code),
    PRIMARY KEY (batch_id, project_code)
);

CREATE TABLE data_batch_asset (
    batch_id text NOT NULL REFERENCES data_batch (batch_id) DEFERRABLE INITIALLY DEFERRED,
    asset_code text NOT NULL,
    version text NOT NULL,
    business_as_of date NOT NULL,
    source_ref text NOT NULL,
    complete_projects text[] NOT NULL,
    PRIMARY KEY (batch_id, asset_code),
    FOREIGN KEY (asset_code, version) REFERENCES asset_template_version (asset_code, version)
);

CREATE TABLE data_batch_current (
    project_codes text[] PRIMARY KEY CHECK (cardinality(project_codes) > 0),
    batch_id text NOT NULL REFERENCES data_batch (batch_id)
);

CREATE TABLE data_batch_reader (
    batch_id text NOT NULL REFERENCES data_batch (batch_id),
    account_id uuid NOT NULL REFERENCES account (id),
    PRIMARY KEY (batch_id, account_id)
);

ALTER TABLE requirement_draft ADD COLUMN requires_data_batch boolean NOT NULL DEFAULT false;
ALTER TABLE requirement_draft ADD COLUMN data_batch_id text REFERENCES data_batch (batch_id);
ALTER TABLE requirement_draft ADD CHECK (requires_data_batch OR data_batch_id IS NULL);
ALTER TABLE requirement_version ADD COLUMN data_batch_id text REFERENCES data_batch (batch_id);
ALTER TABLE report_version ADD COLUMN data_batch_fields jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(data_batch_fields) = 'object');

CREATE TABLE data_batch_check (
    id uuid PRIMARY KEY,
    requirement_version_id uuid NOT NULL REFERENCES requirement_version (id),
    checked_at timestamptz NOT NULL,
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object')
);

CREATE INDEX ix_data_batch_check_version ON data_batch_check (requirement_version_id, checked_at);

CREATE TABLE report_batch_check (
    report_version_id uuid NOT NULL REFERENCES report_version (id),
    check_id uuid NOT NULL REFERENCES data_batch_check (id),
    PRIMARY KEY (report_version_id, check_id)
);
