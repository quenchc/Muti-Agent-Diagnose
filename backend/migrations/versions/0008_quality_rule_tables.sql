CREATE TABLE quality_rule_draft (
    asset text NOT NULL,
    code text NOT NULL,
    revision integer NOT NULL CHECK (revision > 0),
    head integer NOT NULL DEFAULT 0 CHECK (head >= 0),
    copied_from integer,
    data jsonb NOT NULL,
    changes jsonb NOT NULL DEFAULT '[]',
    edited_by uuid NOT NULL REFERENCES account (id),
    PRIMARY KEY (asset, code)
);

CREATE TABLE quality_rule_trial (
    id uuid PRIMARY KEY,
    asset text NOT NULL,
    code text NOT NULL,
    revision integer NOT NULL,
    fingerprint text NOT NULL,
    data jsonb NOT NULL,
    approved boolean NOT NULL,
    result jsonb NOT NULL,
    created_by uuid NOT NULL REFERENCES account (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (asset, code) REFERENCES quality_rule_draft (asset, code),
    UNIQUE (asset, code, id)
);
CREATE INDEX ix_quality_rule_trial_series ON quality_rule_trial (asset, code, created_at DESC);

CREATE TABLE quality_rule_release (
    asset text NOT NULL,
    code text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    draft_revision integer NOT NULL,
    data jsonb NOT NULL,
    changes jsonb NOT NULL,
    copied_from integer,
    trial_id uuid NOT NULL,
    released_by uuid NOT NULL REFERENCES account (id),
    released_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (asset, code, version),
    FOREIGN KEY (asset, code, trial_id) REFERENCES quality_rule_trial (asset, code, id),
    FOREIGN KEY (asset, code, copied_from) REFERENCES quality_rule_release (asset, code, version)
);

CREATE TABLE quality_field_catalog (
    asset text NOT NULL,
    version text NOT NULL,
    project_code text NOT NULL,
    data jsonb NOT NULL,
    PRIMARY KEY (asset, version, project_code),
    FOREIGN KEY (asset, version, project_code) REFERENCES asset_template_scope (asset_code, version, project_code)
);
