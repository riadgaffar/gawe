-- Migration 0017 (M33): governed changes to people and roles.
--
-- The application still has no write on user_roles or roles, and no wider write on users.status.
-- It records a change in people_changes and calls apply_people_change(id), a SECURITY DEFINER
-- function that checks the change, its approval and the person, applies it and marks it applied
-- in one transaction. A role moves only if two rows written on different paths (the change and
-- the approval) agree on the run, the step and the action hash, name three different people, and
-- the decider is unchanged since deciding.
--
-- Refusals raise SQLSTATE 'GP001' with the code as the message, one fixed code per check.

-- ------------------------------------------------------------ users.auth_revision

-- A number that only goes up. Any change to a person's status or roles moves it, by trigger, so
-- no path can skip it. A proposal binds the revision it saw.
ALTER TABLE users ADD COLUMN auth_revision bigint NOT NULL DEFAULT 0
    CONSTRAINT users_auth_revision_not_negative CHECK (auth_revision >= 0);

-- Status changes (the first sign-in included) add one. A statement can't set the revision
-- itself, whoever runs it: only the role trigger below, one level down, may move it.
CREATE FUNCTION users_auth_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.auth_revision IS DISTINCT FROM OLD.auth_revision AND pg_trigger_depth() < 2 THEN
        RAISE EXCEPTION 'a user''s authorization revision is moved only by triggers'
            USING ERRCODE = '42501';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status THEN
        NEW.auth_revision := NEW.auth_revision + 1;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_auth_revision BEFORE UPDATE ON users
    FOR EACH ROW EXECUTE FUNCTION users_auth_revision();

-- A role added or removed adds one to the person's revision. SECURITY DEFINER: whoever changes
-- user_roles, the revision moves, and the application gets no UPDATE on the column for it.
CREATE FUNCTION user_roles_auth_revision() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE
    who uuid := CASE WHEN TG_OP = 'DELETE' THEN OLD.user_id ELSE NEW.user_id END;
BEGIN
    UPDATE users SET auth_revision = auth_revision + 1 WHERE id = who;
    RETURN NULL;
END $$;
CREATE TRIGGER user_roles_auth_revision AFTER INSERT OR DELETE ON user_roles
    FOR EACH ROW EXECUTE FUNCTION user_roles_auth_revision();
REVOKE ALL ON FUNCTION user_roles_auth_revision() FROM PUBLIC;

-- ------------------------------------------------------------ approvals.decider_revision

-- The decider's revision at the moment the decision is written. Applying a people change needs
-- the decider's revision now to equal it, so any change to them since voids the approval.
ALTER TABLE approvals ADD COLUMN decider_revision bigint;

-- The application inserts every approval undecided (the store already does). The owner's own
-- inserts (fixtures, repairs) are left alone; they never carry a decider_revision either.
CREATE FUNCTION approvals_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.decider_revision IS NOT NULL
        OR (current_user = 'gawe_app'
            AND (NEW.decision IS NOT NULL OR NEW.decided_by IS NOT NULL
                 OR NEW.decided_at IS NOT NULL)) THEN
        RAISE EXCEPTION 'an approval is inserted undecided' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approvals_insert_guard BEFORE INSERT ON approvals
    FOR EACH ROW EXECUTE FUNCTION approvals_insert_guard();

-- Deciding records the decider's revision, whatever the statement supplied. Once decided, the
-- decision, the decider, the time and the revision never change.
CREATE FUNCTION approvals_decision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.decision IS NOT NULL THEN
        IF NEW.decision IS DISTINCT FROM OLD.decision
            OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
            OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
            OR NEW.decider_revision IS DISTINCT FROM OLD.decider_revision THEN
            RAISE EXCEPTION 'an approval is decided once' USING ERRCODE = '42501';
        END IF;
    ELSIF NEW.decision IS NOT NULL THEN
        NEW.decider_revision := (SELECT auth_revision FROM users WHERE id = NEW.decided_by);
    ELSIF NEW.decider_revision IS NOT NULL THEN
        RAISE EXCEPTION 'decider_revision is set by deciding' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approvals_decision_guard BEFORE UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION approvals_decision_guard();

-- ------------------------------------------------------------------- grantable_roles

-- The roles that can be granted: the engine's own and every approver role in the loaded rules.
-- The API rewrites it at startup; roles held but not listed can be removed, not granted.
CREATE TABLE grantable_roles (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    name      text NOT NULL CHECK (name ~ '^[a-z][a-z0-9_]{0,63}$'),
    PRIMARY KEY (tenant_id, name)
);

-- The API rewrites a tenant's list through this function, since the application has DELETE on
-- no table (tests/sql/test_app_role.sql).
CREATE FUNCTION people_set_grantable_roles(tenant uuid, names text[]) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER AS $$
BEGIN
    DELETE FROM grantable_roles WHERE tenant_id = tenant AND NOT name = ANY (names);
    INSERT INTO grantable_roles (tenant_id, name)
    SELECT tenant, n FROM unnest(names) AS n
    ON CONFLICT (tenant_id, name) DO NOTHING;
END $$;
REVOKE ALL ON FUNCTION people_set_grantable_roles(uuid, text[]) FROM PUBLIC;

-- ------------------------------------------------------------------- people_changes

CREATE TABLE people_changes (
    id             uuid PRIMARY KEY,
    tenant_id      uuid NOT NULL REFERENCES tenants(id),
    subject        uuid,
    email          text,
    kind           text NOT NULL CHECK (kind IN ('invite', 'roles', 'disable', 'enable')),
    display_name   text,
    roles_added    text[] NOT NULL DEFAULT '{}',
    roles_removed  text[] NOT NULL DEFAULT '{}',
    -- Follows from what the change does (D2): anything that adds needs a second person.
    needs_approval boolean GENERATED ALWAYS AS (
        kind IN ('invite', 'enable') OR cardinality(roles_added) > 0) STORED,
    base_revision  bigint,
    proposed_by    uuid,
    source         text NOT NULL CHECK (source IN ('api', 'operator')),
    -- uuid5(namespace, id), written in the insert, before the run exists: no foreign key.
    run_id         uuid,
    approval_id    uuid REFERENCES approvals(id),
    state          text NOT NULL DEFAULT 'proposed' CHECK (state IN (
        'proposed', 'applied', 'rejected', 'expired', 'cancelled', 'superseded', 'refused')),
    code           text CHECK (code IS NULL OR code ~ '^[a-z][a-z_]{0,63}$'),
    created_at     timestamptz NOT NULL DEFAULT now(),
    settled_at     timestamptz,
    FOREIGN KEY (tenant_id, subject) REFERENCES users (tenant_id, id),
    FOREIGN KEY (tenant_id, proposed_by) REFERENCES users (tenant_id, id),
    CONSTRAINT people_changes_invite_email CHECK ((kind = 'invite') = (email IS NOT NULL)),
    CONSTRAINT people_changes_email_shape CHECK (
        email IS NULL OR (btrim(email) <> '' AND char_length(email) <= 320)),
    CONSTRAINT people_changes_subject CHECK (subject IS NOT NULL OR kind = 'invite'),
    -- No base for a new invite; every change to an existing person binds one.
    CONSTRAINT people_changes_base CHECK ((subject IS NULL) = (base_revision IS NULL)
                                          OR (kind = 'invite' AND state = 'applied')),
    CONSTRAINT people_changes_name CHECK (display_name IS NULL OR (
        kind = 'invite'
        AND char_length(display_name) BETWEEN 1 AND 100
        AND display_name = btrim(display_name)
        AND display_name !~ '[[:cntrl:]]')),
    CONSTRAINT people_changes_roles_by_kind CHECK (
        CASE kind
            WHEN 'roles' THEN cardinality(roles_added) + cardinality(roles_removed) > 0
            WHEN 'invite' THEN cardinality(roles_removed) = 0
            ELSE cardinality(roles_added) = 0 AND cardinality(roles_removed) = 0
        END),
    CONSTRAINT people_changes_roles_disjoint CHECK (NOT (roles_added && roles_removed)),
    -- An API change that needs approval has a run; nothing else does. An operator's invite,
    -- enable or grant is recorded without one.
    CONSTRAINT people_changes_run CHECK ((run_id IS NOT NULL) = (source = 'api' AND needs_approval)),
    CONSTRAINT people_changes_proposer CHECK ((source = 'api') = (proposed_by IS NOT NULL)),
    CONSTRAINT people_changes_settled CHECK ((state = 'proposed') = (settled_at IS NULL)),
    CONSTRAINT people_changes_code CHECK (
        CASE state
            WHEN 'refused' THEN code IS NOT NULL
            WHEN 'proposed' THEN code IS NULL
            WHEN 'applied' THEN code IS NULL
            ELSE true
        END),
    CONSTRAINT people_changes_approval CHECK (approval_id IS NULL OR state = 'applied')
);
CREATE UNIQUE INDEX people_changes_approval_once ON people_changes (approval_id)
    WHERE approval_id IS NOT NULL;
-- One open invite per email per tenant (D5): a second is refused until the first settles.
CREATE UNIQUE INDEX people_changes_open_invite ON people_changes (tenant_id, lower(email))
    WHERE kind = 'invite' AND state = 'proposed';
CREATE INDEX people_changes_open ON people_changes (tenant_id, state) WHERE state = 'proposed';
CREATE INDEX people_changes_subject ON people_changes (tenant_id, subject);

-- The arrays are kept sorted and free of repeats, so equal changes compare equal.
CREATE FUNCTION people_changes_insert_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.roles_added IS DISTINCT FROM
            ARRAY(SELECT DISTINCT r FROM unnest(NEW.roles_added) AS r ORDER BY r)
        OR NEW.roles_removed IS DISTINCT FROM
            ARRAY(SELECT DISTINCT r FROM unnest(NEW.roles_removed) AS r ORDER BY r) THEN
        RAISE EXCEPTION 'roles are recorded sorted and once each' USING ERRCODE = '23514';
    END IF;
    IF current_user = 'gawe_app'
        AND (NEW.state <> 'proposed' OR NEW.approval_id IS NOT NULL OR NEW.code IS NOT NULL
             OR NEW.settled_at IS NOT NULL OR NEW.source = 'operator') THEN
        RAISE EXCEPTION 'the application records a change proposed, from the API'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER people_changes_insert_guard BEFORE INSERT ON people_changes
    FOR EACH ROW EXECUTE FUNCTION people_changes_insert_guard();

-- Only proposed -> an end state, never back, never a change to the values or the binding. The
-- application may set every end state except applied, which only apply_people_change sets (with
-- the approval used and, for a new invite, the person created).
CREATE FUNCTION people_changes_state_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state <> 'proposed' THEN
        RAISE EXCEPTION 'a settled change never changes' USING ERRCODE = '42501';
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
        OR NEW.email IS DISTINCT FROM OLD.email OR NEW.kind IS DISTINCT FROM OLD.kind
        OR NEW.display_name IS DISTINCT FROM OLD.display_name
        OR NEW.roles_added IS DISTINCT FROM OLD.roles_added
        OR NEW.roles_removed IS DISTINCT FROM OLD.roles_removed
        OR NEW.base_revision IS DISTINCT FROM OLD.base_revision
        OR NEW.proposed_by IS DISTINCT FROM OLD.proposed_by
        OR NEW.source IS DISTINCT FROM OLD.source OR NEW.run_id IS DISTINCT FROM OLD.run_id
        OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'a change''s values and binding never change' USING ERRCODE = '42501';
    END IF;
    IF NEW.state = 'proposed' AND NEW IS DISTINCT FROM OLD THEN
        RAISE EXCEPTION 'a change moves only out of proposed' USING ERRCODE = '42501';
    END IF;
    IF NEW.state = 'applied' AND current_user = 'gawe_app' THEN
        RAISE EXCEPTION 'only apply_people_change marks a change applied' USING ERRCODE = '42501';
    END IF;
    IF NEW.subject IS DISTINCT FROM OLD.subject
        AND NOT (OLD.subject IS NULL AND OLD.kind = 'invite' AND NEW.state = 'applied') THEN
        RAISE EXCEPTION 'a change''s subject never changes' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER people_changes_state_guard BEFORE UPDATE ON people_changes
    FOR EACH ROW EXECUTE FUNCTION people_changes_state_guard();

-- The sweep's people_changes jobs belong to a tenant, as daily_review jobs do: one per change that
-- needs attention (an orphan, an expired approval, a run that ended unsettled), and an orphan has
-- no run to name.
ALTER TABLE maintenance_jobs DROP CONSTRAINT maintenance_jobs_tenant_scope;
ALTER TABLE maintenance_jobs ADD CONSTRAINT maintenance_jobs_tenant_scope CHECK (
    (run_id IS NULL) = COALESCE(record->>'kind' IN ('daily_review', 'people_changes'), false)
);

-- ------------------------------------------------------------------- functions

-- D4's tenant lock, without an UPDATE grant on tenants. Every people change takes it first.
-- NO KEY UPDATE, not UPDATE: it serializes people changes in a tenant, but doesn't block the
-- FOR KEY SHARE that every foreign key to tenants takes, so runs and other rows go on being
-- written while a change holds it.
CREATE FUNCTION people_lock_tenant(tenant uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER AS $$
BEGIN
    PERFORM 1 FROM tenants WHERE id = tenant FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown tenant' USING ERRCODE = 'GP001';
    END IF;
END $$;

-- An active admin and a different active security_admin, both people.
CREATE FUNCTION people_governing_pair(tenant uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1
        FROM users a
        JOIN user_roles ura ON ura.user_id = a.id
        JOIN roles ra ON ra.id = ura.role_id AND ra.name = 'admin'
        JOIN users s ON s.tenant_id = a.tenant_id AND s.id <> a.id
        JOIN user_roles urs ON urs.user_id = s.id
        JOIN roles rs ON rs.id = urs.role_id AND rs.name = 'security_admin'
        WHERE a.tenant_id = tenant
          AND a.kind = 'person' AND a.status = 'active'
          AND s.kind = 'person' AND s.status = 'active')
$$;

CREATE FUNCTION people_refuse(code text) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    RAISE EXCEPTION '%', code USING ERRCODE = 'GP001';
END $$;

-- D6: applies one recorded change, or raises one fixed code and changes nothing. The caller
-- settles a refused change in its own transaction (D7). Returns the person's new revision.
CREATE FUNCTION apply_people_change(change_id uuid) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE
    tenant    uuid;
    c         people_changes%ROWTYPE;
    person    users%ROWTYPE;
    st        steps%ROWTYPE;
    ap        approvals%ROWTYPE;
    decider   users%ROWTYPE;
    who       uuid;
    held      text[];
    to_add    text[];
    to_remove text[];
    new_rev   bigint;
BEGIN
    SELECT pc.tenant_id INTO tenant FROM people_changes pc WHERE pc.id = change_id;
    IF NOT FOUND THEN
        PERFORM people_refuse('not_proposed');
    END IF;
    -- The tenant first, then the change, then the person (D4).
    PERFORM people_lock_tenant(tenant);
    SELECT * INTO c FROM people_changes WHERE id = change_id FOR UPDATE;

    -- 1. The change is proposed.
    IF c.state = 'applied' THEN
        PERFORM people_refuse('already_applied');
    ELSIF c.state <> 'proposed' THEN
        PERFORM people_refuse('not_proposed');
    END IF;

    -- 2-3. Whether it needs approval follows from its content; if it does, the approval.
    IF c.needs_approval THEN
        IF c.run_id IS NULL THEN
            PERFORM people_refuse('approval_required');
        END IF;
        -- The run's server-written step `apply`, in its current plan, naming this change.
        SELECT s.* INTO st
        FROM runs r
        JOIN plans p ON p.run_id = r.id AND p.version = r.current_plan_version
        JOIN steps s ON s.plan_id = p.id AND s.run_id = r.id
        WHERE r.id = c.run_id AND r.tenant_id = c.tenant_id
          AND s.step_key = 'apply' AND s.tool_name = 'gawe.people.apply'
          AND s.resolved_args ->> 'change_id' = c.id::text;
        IF NOT FOUND THEN
            PERFORM people_refuse('approval_missing');
        END IF;
        SELECT * INTO ap FROM approvals
        WHERE step_id = st.id
        ORDER BY requested_at DESC, id DESC LIMIT 1;
        IF NOT FOUND OR ap.decision IS NULL THEN
            PERFORM people_refuse('approval_missing');
        END IF;
        IF ap.decision <> 'approved' THEN
            PERFORM people_refuse('approval_rejected');
        END IF;
        IF st.action_hash IS NULL OR ap.action_hash <> st.action_hash
            OR ap.approver_role <> 'security_admin' THEN
            PERFORM people_refuse('approval_mismatch');
        END IF;
        IF ap.decided_at > ap.expires_at OR now() > ap.expires_at THEN
            PERFORM people_refuse('approval_expired');
        END IF;
        IF ap.decided_by = c.proposed_by OR ap.decided_by = c.subject THEN
            PERFORM people_refuse('self_approval');
        END IF;
        SELECT * INTO decider FROM users WHERE id = ap.decided_by AND tenant_id = c.tenant_id;
        IF NOT FOUND OR ap.decider_revision IS NULL
            OR decider.auth_revision <> ap.decider_revision
            OR decider.status <> 'active' OR decider.kind <> 'person'
            OR NOT EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
                           WHERE ur.user_id = decider.id AND r.name = 'security_admin') THEN
            PERFORM people_refuse('approval_void');
        END IF;
        IF EXISTS (SELECT 1 FROM people_changes WHERE approval_id = ap.id) THEN
            PERFORM people_refuse('approval_reused');
        END IF;
    END IF;

    -- 4. The base: the person as proposed, or, for a new invite, nobody with the email.
    IF c.subject IS NULL THEN
        IF EXISTS (SELECT 1 FROM users
                   WHERE tenant_id = c.tenant_id AND lower(email) = lower(c.email)) THEN
            PERFORM people_refuse('person_changed');
        END IF;
    ELSE
        SELECT * INTO person FROM users
        WHERE id = c.subject AND tenant_id = c.tenant_id FOR UPDATE;
        IF person.auth_revision <> c.base_revision THEN
            PERFORM people_refuse('person_changed');
        END IF;
    END IF;

    -- 5. The guards.
    IF c.subject IS NOT NULL AND person.kind <> 'person' THEN
        PERFORM people_refuse('not_a_person');
    END IF;
    IF EXISTS (SELECT 1 FROM unnest(c.roles_added) AS r
               WHERE NOT EXISTS (SELECT 1 FROM grantable_roles g
                                 WHERE g.tenant_id = c.tenant_id AND g.name = r)) THEN
        PERFORM people_refuse('unknown_role');
    END IF;

    held := CASE WHEN c.subject IS NULL THEN '{}'::text[] ELSE ARRAY(
        SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id
        WHERE ur.user_id = c.subject) END;
    to_add := ARRAY(SELECT x FROM unnest(c.roles_added) AS x WHERE NOT x = ANY (held));
    to_remove := ARRAY(SELECT x FROM unnest(c.roles_removed) AS x WHERE x = ANY (held));

    -- Apply.
    IF c.kind = 'invite' THEN
        IF c.subject IS NULL THEN
            INSERT INTO users (tenant_id, email, display_name, kind, status)
            VALUES (c.tenant_id, c.email, c.display_name, 'person', 'invited')
            RETURNING id INTO who;
        ELSE
            -- A re-invite: only someone still invited and never linked.
            IF person.status <> 'invited' OR EXISTS (
                    SELECT 1 FROM user_identities WHERE user_id = person.id) THEN
                PERFORM people_refuse('person_changed');
            END IF;
            IF cardinality(to_add) = 0 AND (c.display_name IS NULL
                    OR c.display_name IS NOT DISTINCT FROM person.display_name) THEN
                PERFORM people_refuse('no_change');
            END IF;
            who := person.id;
            IF c.display_name IS NOT NULL THEN
                UPDATE users SET display_name = c.display_name WHERE id = who;
            END IF;
        END IF;
    ELSIF c.kind = 'roles' THEN
        IF cardinality(to_add) + cardinality(to_remove) = 0 THEN
            PERFORM people_refuse('no_change');
        END IF;
        who := person.id;
    ELSIF c.kind = 'disable' THEN
        IF person.status = 'disabled' THEN
            PERFORM people_refuse('no_change');
        END IF;
        who := person.id;
        UPDATE users SET status = 'disabled' WHERE id = who;
        UPDATE sessions SET revoked_at = now() WHERE user_id = who AND revoked_at IS NULL;
    ELSE -- enable: active if linked, else invited again, as the operator command does
        IF person.status <> 'disabled' THEN
            PERFORM people_refuse('no_change');
        END IF;
        who := person.id;
        UPDATE users SET status = CASE
            WHEN EXISTS (SELECT 1 FROM user_identities WHERE user_id = who) THEN 'active'
            ELSE 'invited' END
        WHERE id = who;
    END IF;

    INSERT INTO roles (tenant_id, name)
    SELECT c.tenant_id, x FROM unnest(to_add) AS x
    ON CONFLICT (tenant_id, name) DO NOTHING;
    INSERT INTO user_roles (tenant_id, user_id, role_id)
    SELECT c.tenant_id, who, r.id FROM roles r
    WHERE r.tenant_id = c.tenant_id AND r.name = ANY (to_add);
    DELETE FROM user_roles ur USING roles r
    WHERE ur.user_id = who AND r.id = ur.role_id AND r.name = ANY (to_remove);

    -- A governing pair afterwards (D4). The exception undoes everything above.
    IF NOT people_governing_pair(c.tenant_id) THEN
        PERFORM people_refuse('no_governing_pair');
    END IF;

    UPDATE people_changes
    SET state = 'applied', settled_at = now(), subject = who,
        approval_id = CASE WHEN c.needs_approval THEN ap.id END
    WHERE id = c.id;

    SELECT auth_revision INTO new_rev FROM users WHERE id = who;
    RETURN new_rev;
END $$;

-- Each function's search_path is pinned to the schema it was created in (public in production;
-- the contract tests' own schema there), then pg_temp last, so nothing a caller puts on its path
-- can stand in for a table or function these run with the owner's rights.
DO $$
DECLARE
    f text;
BEGIN
    FOREACH f IN ARRAY ARRAY['user_roles_auth_revision()', 'people_set_grantable_roles(uuid, text[])',
                             'people_lock_tenant(uuid)', 'people_governing_pair(uuid)',
                             'apply_people_change(uuid)'] LOOP
        EXECUTE format('ALTER FUNCTION %s SET search_path = pg_catalog, %I, pg_temp',
                       f, current_schema());
    END LOOP;
END $$;

REVOKE ALL ON FUNCTION people_lock_tenant(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION apply_people_change(uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION people_refuse(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION people_governing_pair(uuid) FROM PUBLIC;

-- ------------------------------------------------------------------- grants

-- Nothing on user_roles, roles, users.status or users.auth_revision.
GRANT EXECUTE ON FUNCTION people_lock_tenant(uuid) TO gawe_app;
GRANT EXECUTE ON FUNCTION apply_people_change(uuid) TO gawe_app;
GRANT EXECUTE ON FUNCTION people_governing_pair(uuid) TO gawe_app;
GRANT SELECT, INSERT ON people_changes TO gawe_app;
GRANT UPDATE (state, code, settled_at) ON people_changes TO gawe_app;
GRANT EXECUTE ON FUNCTION people_set_grantable_roles(uuid, text[]) TO gawe_app;
GRANT SELECT ON grantable_roles TO gawe_app;
