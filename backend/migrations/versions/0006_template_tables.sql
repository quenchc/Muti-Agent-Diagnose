CREATE TABLE asset_template_version (
    asset_code text NOT NULL,
    version text NOT NULL,
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    dependencies jsonb NOT NULL CHECK (jsonb_typeof(dependencies) = 'object'),
    source_file text NOT NULL,
    imported_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (asset_code, version)
);

CREATE TABLE asset_template_scope (
    asset_code text NOT NULL,
    version text NOT NULL,
    project_code text NOT NULL REFERENCES project (code),
    PRIMARY KEY (asset_code, version, project_code),
    FOREIGN KEY (asset_code, version) REFERENCES asset_template_version (asset_code, version)
);

CREATE INDEX ix_asset_template_scope_project ON asset_template_scope (project_code, asset_code, version);

CREATE TABLE asset_template_row (
    row_ref uuid PRIMARY KEY,
    asset_code text NOT NULL,
    version text NOT NULL,
    project_code text,
    row_no integer NOT NULL CHECK (row_no > 0),
    source_line integer NOT NULL CHECK (source_line > 1),
    data jsonb NOT NULL CHECK (jsonb_typeof(data) = 'object'),
    UNIQUE (asset_code, version, row_no),
    FOREIGN KEY (asset_code, version) REFERENCES asset_template_version (asset_code, version),
    FOREIGN KEY (asset_code, version, project_code)
        REFERENCES asset_template_scope (asset_code, version, project_code),
    CHECK (project_code IS NOT DISTINCT FROM lower(data ->> 'project_id'))
);

CREATE INDEX ix_asset_template_row_project
    ON asset_template_row (asset_code, version, project_code, row_no);

CREATE TABLE asset_preview_config (
    asset_code text PRIMARY KEY,
    config jsonb NOT NULL CHECK (jsonb_typeof(config) = 'object')
);
