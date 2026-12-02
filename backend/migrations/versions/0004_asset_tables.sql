CREATE TABLE asset_catalog (
    asset_code text NOT NULL,
    dictionary_version text NOT NULL,
    label text NOT NULL,
    owner_ref text,
    definition jsonb NOT NULL CHECK (jsonb_typeof(definition) = 'object'),
    PRIMARY KEY (asset_code, dictionary_version)
);

CREATE TABLE asset_project (
    project_id text PRIMARY KEY REFERENCES project (code),
    project_type text NOT NULL CHECK (project_type IN ('research', 'production', 'handoff')),
    customer_code text NOT NULL,
    division_code text NOT NULL,
    region text NOT NULL CHECK (region IN ('CN', 'overseas')),
    status text NOT NULL CHECK (status IN ('进行中', '已完成', '暂停', '已取消')),
    UNIQUE (project_id, project_type)
);

CREATE TABLE asset_source_project_mapping (
    source_system text NOT NULL CHECK (source_system IN ('RD', 'PROD')),
    source_project_no text NOT NULL,
    project_id text,
    project_type text,
    verification_status text NOT NULL CHECK (verification_status IN ('verified', 'pending', 'conflict')),
    verification_ref text,
    PRIMARY KEY (source_system, source_project_no),
    UNIQUE (source_system, source_project_no, project_id),
    FOREIGN KEY (project_id, project_type) REFERENCES asset_project (project_id, project_type),
    CONSTRAINT ck_asset_mapping_verified_link CHECK (
        (verification_status = 'verified' AND project_id IS NOT NULL AND project_type IS NOT NULL
            AND verification_ref IS NOT NULL AND verification_ref ~ '[^[:space:]]')
        OR (verification_status <> 'verified' AND project_id IS NULL AND project_type IS NULL)
    ),
    CONSTRAINT ck_asset_mapping_project_scope CHECK (
        (source_system = 'RD' AND project_type IN ('research', 'handoff'))
        OR (source_system = 'PROD' AND project_type IN ('production', 'handoff'))
    )
);

CREATE TABLE asset_milestone (
    project_id text NOT NULL,
    milestone_no text NOT NULL,
    source_system text NOT NULL,
    source_project_no text NOT NULL,
    status text NOT NULL CHECK (status IN ('未开始', '进行中', '已完成', '已取消')),
    first_commitment_date date NOT NULL,
    effective_due_date date NOT NULL,
    actual_completion_date date,
    cancellation_effective_date date,
    owner_ref text NOT NULL,
    PRIMARY KEY (project_id, milestone_no),
    FOREIGN KEY (source_system, source_project_no, project_id)
        REFERENCES asset_source_project_mapping (source_system, source_project_no, project_id),
    CONSTRAINT ck_asset_milestone_completion CHECK ((status = '已完成') = (actual_completion_date IS NOT NULL)),
    CONSTRAINT ck_asset_milestone_cancellation CHECK ((status = '已取消') = (cancellation_effective_date IS NOT NULL))
);

CREATE INDEX ix_asset_milestone_project_due ON asset_milestone (project_id, effective_due_date);

CREATE TABLE asset_delivery_history (
    project_id text NOT NULL,
    milestone_no text NOT NULL,
    sequence_no integer NOT NULL CHECK (sequence_no > 0),
    event_type text NOT NULL,
    approved_on date NOT NULL,
    previous_due_date date,
    new_due_date date,
    cancellation_effective_date date,
    decision_ref text NOT NULL CHECK (btrim(decision_ref) <> ''),
    PRIMARY KEY (project_id, milestone_no, sequence_no),
    FOREIGN KEY (project_id, milestone_no) REFERENCES asset_milestone (project_id, milestone_no),
    CONSTRAINT ck_asset_delivery_event_shape CHECK (
        (event_type = 'reschedule' AND previous_due_date IS NOT NULL AND new_due_date IS NOT NULL
            AND cancellation_effective_date IS NULL)
        OR (event_type = 'cancel' AND previous_due_date IS NULL AND new_due_date IS NULL
            AND cancellation_effective_date IS NOT NULL AND cancellation_effective_date >= approved_on)
    )
);

CREATE TABLE asset_research_task (
    project_id text NOT NULL,
    task_no text NOT NULL,
    source_system text NOT NULL CHECK (source_system = 'RD'),
    source_project_no text NOT NULL,
    status text NOT NULL CHECK (status IN ('计划中', '进行中', '已完成', '搁置')),
    planned_start_date date NOT NULL,
    planned_completion_date date NOT NULL,
    actual_completion_date date,
    stage text NOT NULL,
    PRIMARY KEY (project_id, task_no),
    FOREIGN KEY (source_system, source_project_no, project_id)
        REFERENCES asset_source_project_mapping (source_system, source_project_no, project_id),
    CHECK (planned_completion_date >= planned_start_date),
    CHECK ((status = '已完成') = (actual_completion_date IS NOT NULL))
);

CREATE TABLE asset_production_batch (
    project_id text NOT NULL,
    batch_no text NOT NULL,
    source_system text NOT NULL CHECK (source_system = 'PROD'),
    source_project_no text NOT NULL,
    status text NOT NULL CHECK (status IN ('排产', '生产中', '完成', '作废')),
    planned_completion_date date NOT NULL,
    actual_completion_date date,
    size integer NOT NULL CHECK (size > 0),
    PRIMARY KEY (project_id, batch_no),
    FOREIGN KEY (source_system, source_project_no, project_id)
        REFERENCES asset_source_project_mapping (source_system, source_project_no, project_id),
    CHECK ((status = '完成') = (actual_completion_date IS NOT NULL))
);

CREATE TABLE asset_quality_record (
    project_id text NOT NULL,
    batch_no text NOT NULL,
    record_no text NOT NULL,
    source_system text NOT NULL CHECK (source_system = 'PROD'),
    source_project_no text NOT NULL,
    status text NOT NULL CHECK (status IN ('待检', '检验中', '合格', '偏差处理中', '已放行')),
    inspection_status text NOT NULL,
    deviation_status text NOT NULL,
    release_status text NOT NULL,
    record_system text NOT NULL,
    PRIMARY KEY (project_id, batch_no, record_no),
    FOREIGN KEY (project_id, batch_no) REFERENCES asset_production_batch (project_id, batch_no),
    FOREIGN KEY (source_system, source_project_no, project_id)
        REFERENCES asset_source_project_mapping (source_system, source_project_no, project_id)
);
