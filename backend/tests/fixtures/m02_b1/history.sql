CREATE TABLE history_document_version (
    id text PRIMARY KEY,
    source_text text NOT NULL
);
CREATE TABLE history_answer (
    id text PRIMARY KEY,
    answer_text text NOT NULL
);
CREATE TABLE history_report (
    id text PRIMARY KEY,
    project_id text NOT NULL,
    document_version_id text NOT NULL REFERENCES history_document_version (id),
    legacy_answer_id text NOT NULL
);
CREATE TABLE history_review (
    report_version_id text PRIMARY KEY REFERENCES history_report (id),
    opinion text NOT NULL
);
CREATE TABLE history_score (
    answer_version_id text REFERENCES history_answer (id),
    metric text,
    value numeric NOT NULL,
    PRIMARY KEY (answer_version_id, metric)
);
CREATE TABLE history_project_grant (
    account_key text,
    project_id text,
    PRIMARY KEY (account_key, project_id)
);

INSERT INTO history_document_version VALUES ('D-v1', 'Original policy'), ('D-v2', 'New policy');
INSERT INTO history_answer VALUES ('A-v1', 'Original answer'), ('A-v2', 'Revised answer');
INSERT INTO history_report VALUES
    ('R-v1', 'P1', 'D-v1', 'A-v1'), ('R-v2', 'P1', 'D-v2', 'A-v2'),
    ('Private-v1', 'P2', 'D-v2', 'A-v2');
INSERT INTO history_review VALUES
    ('R-v1', 'Original opinion'), ('R-v2', 'Later opinion'), ('Private-v1', 'Private opinion');
INSERT INTO history_score VALUES
    ('A-v1', 'faithfulness', 0.91), ('A-v1', 'answer_relevancy', 0.81),
    ('A-v1', 'context_recall', 0.71), ('A-v2', 'faithfulness', 0.42),
    ('A-v2', 'answer_relevancy', 0.32), ('A-v2', 'context_recall', 0.22);
INSERT INTO history_project_grant VALUES ('reader', 'P1'), ('outsider', 'P2');
