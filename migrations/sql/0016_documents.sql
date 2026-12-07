-- M37: which document version a run read, and every eligible attempt to start one from a
-- source's document.
--
-- runs.document_ref holds ids, a hash, sizes and marks (never text), set once when the run is
-- made. A nullable column with no default is added without rewriting the table; the gawe_app
-- role's table-level grants (0004) cover it.
ALTER TABLE runs ADD COLUMN document_ref jsonb
    CONSTRAINT runs_document_ref_shape CHECK (
        document_ref IS NULL OR (
            jsonb_typeof(document_ref) = 'object'
            AND document_ref ? 'document_id'
            AND document_ref ? 'version_id'
            AND (document_ref->>'sha256') ~ '^[0-9a-f]{64}$'
            AND source_id IS NOT NULL
        )
    );

-- D10: coverage. One row per eligible attempt: accepted (with the run it started) or refused
-- (with a code about the document). Ids and codes only. Written once; never changed or deleted.
CREATE TABLE document_attempts (
    id              uuid PRIMARY KEY,
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    profile         text NOT NULL CHECK (profile ~ '^[a-z][a-z0-9_]{0,63}$'),
    source_id       text NOT NULL CHECK (source_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    outcome         text NOT NULL CHECK (outcome IN ('accepted', 'refused')),
    code            text CHECK (code IS NULL OR code ~ '^[a-z_]{1,40}$'),
    run_id          uuid,
    acting_user_id  uuid NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    CHECK ((outcome = 'accepted') = (run_id IS NOT NULL)),
    CHECK ((outcome = 'refused') = (code IS NOT NULL)),
    FOREIGN KEY (tenant_id, acting_user_id) REFERENCES users (tenant_id, id),
    FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id)
);
CREATE INDEX document_attempts_by_record
    ON document_attempts (tenant_id, source_id, created_at);
CREATE INDEX document_attempts_by_time ON document_attempts (tenant_id, created_at);

CREATE FUNCTION document_attempts_write_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'document attempts are written once (% is not allowed)', TG_OP
        USING ERRCODE = '42501';
END $$;
CREATE TRIGGER document_attempts_write_once
    BEFORE UPDATE OR DELETE ON document_attempts
    FOR EACH ROW EXECUTE FUNCTION document_attempts_write_once();

GRANT SELECT, INSERT ON document_attempts TO gawe_app;
