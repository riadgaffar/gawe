-- M30: versions of each tenant's app settings, and the version each run reads.
--
-- A version is never edited: its values, their hash, its number and the version it replaces are
-- fixed when it is written. Only its state moves, and only along proposed -> active | rejected |
-- superseded and active -> retired; the run that applies a proposal may be recorded once. At most
-- one version per tenant and app is active. Rows are never deleted.
CREATE TABLE tenant_settings_versions (
    tenant_id       uuid NOT NULL REFERENCES tenants(id),
    app             text NOT NULL CHECK (app ~ '^[a-z][a-z0-9_]{0,63}$'),
    version         integer NOT NULL CHECK (version >= 1),
    state           text NOT NULL
        CHECK (state IN ('proposed', 'active', 'rejected', 'superseded', 'retired')),
    settings        jsonb NOT NULL CHECK (jsonb_typeof(settings) = 'object'),
    settings_sha256 text NOT NULL CHECK (settings_sha256 ~ '^[0-9a-f]{64}$'),
    -- Version 1 is seeded from the settings file or the app's defaults and replaces nothing;
    -- every later version names the one it replaces.
    base_version    integer CHECK (base_version >= 1 AND base_version < version),
    proposed_by     uuid,
    decided_by      uuid,
    run_id          uuid,
    dry_run         jsonb CHECK (dry_run IS NULL OR jsonb_typeof(dry_run) = 'object'),
    created_at      timestamptz NOT NULL DEFAULT now(),
    decided_at      timestamptz,
    PRIMARY KEY (tenant_id, app, version),
    CHECK ((version = 1) = (base_version IS NULL)),
    CHECK (version = 1 OR proposed_by IS NOT NULL),
    FOREIGN KEY (tenant_id, proposed_by) REFERENCES users (tenant_id, id),
    FOREIGN KEY (tenant_id, decided_by) REFERENCES users (tenant_id, id),
    FOREIGN KEY (tenant_id, run_id) REFERENCES runs (tenant_id, id)
);
CREATE UNIQUE INDEX tenant_settings_one_active
    ON tenant_settings_versions (tenant_id, app) WHERE state = 'active';

CREATE FUNCTION tenant_settings_versions_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'UPDATE' THEN
        RAISE EXCEPTION 'tenant_settings_versions rows are never deleted (% is not allowed)', TG_OP
            USING ERRCODE = '42501';
    END IF;
    IF NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.app IS DISTINCT FROM OLD.app
        OR NEW.version IS DISTINCT FROM OLD.version
        OR NEW.settings IS DISTINCT FROM OLD.settings
        OR NEW.settings_sha256 IS DISTINCT FROM OLD.settings_sha256
        OR NEW.base_version IS DISTINCT FROM OLD.base_version
        OR NEW.proposed_by IS DISTINCT FROM OLD.proposed_by
        OR NEW.dry_run IS DISTINCT FROM OLD.dry_run
        OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'a settings version is never edited; propose a new one'
            USING ERRCODE = '42501';
    END IF;
    IF OLD.run_id IS NOT NULL AND NEW.run_id IS DISTINCT FROM OLD.run_id THEN
        RAISE EXCEPTION 'a settings version''s run is recorded once' USING ERRCODE = '42501';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state AND NOT (
        (OLD.state = 'proposed' AND NEW.state IN ('active', 'rejected', 'superseded'))
        OR (OLD.state = 'active' AND NEW.state = 'retired')
    ) THEN
        RAISE EXCEPTION 'a settings version cannot go from % to %', OLD.state, NEW.state
            USING ERRCODE = '42501';
    END IF;
    IF NEW.state = OLD.state AND (NEW.decided_by IS DISTINCT FROM OLD.decided_by
                                  OR NEW.decided_at IS DISTINCT FROM OLD.decided_at) THEN
        RAISE EXCEPTION 'a settings version''s decision is recorded with its state'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tenant_settings_versions_guard_update
    BEFORE UPDATE OR DELETE ON tenant_settings_versions
    FOR EACH ROW EXECUTE FUNCTION tenant_settings_versions_guard();
CREATE TRIGGER tenant_settings_versions_no_truncate
    BEFORE TRUNCATE ON tenant_settings_versions
    FOR EACH STATEMENT EXECUTE FUNCTION tenant_settings_versions_guard();
GRANT SELECT, INSERT, UPDATE ON tenant_settings_versions TO gawe_app;

-- The settings version a run reads for every decision. Runs from before M30 have none and read
-- the tenant's active version. Nullable with no default: added without rewriting the table, and
-- the limited role's table-level grants (0004) cover it.
ALTER TABLE runs ADD COLUMN settings_version integer
    CONSTRAINT runs_settings_version_valid CHECK (settings_version IS NULL OR settings_version >= 1);
