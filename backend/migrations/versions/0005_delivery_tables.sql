CREATE TABLE delivery_asset_version (
    asset_version text PRIMARY KEY,
    snapshot_date date NOT NULL,
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$')
);

CREATE TABLE delivery_asset_project (
    asset_version text NOT NULL REFERENCES delivery_asset_version (asset_version),
    project_code text NOT NULL REFERENCES project (code),
    records jsonb NOT NULL CHECK (jsonb_typeof(records) = 'array'),
    PRIMARY KEY (asset_version, project_code)
);

CREATE TABLE delivery_stat_batch (
    batch_id text PRIMARY KEY,
    asset_version text NOT NULL REFERENCES delivery_asset_version (asset_version),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    registered_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (batch_id, asset_version)
);

CREATE TABLE delivery_stat_scope (
    batch_id text NOT NULL,
    asset_version text NOT NULL,
    project_code text NOT NULL,
    evidence jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    PRIMARY KEY (batch_id, project_code),
    FOREIGN KEY (batch_id, asset_version) REFERENCES delivery_stat_batch (batch_id, asset_version),
    FOREIGN KEY (asset_version, project_code) REFERENCES delivery_asset_project (asset_version, project_code)
);
