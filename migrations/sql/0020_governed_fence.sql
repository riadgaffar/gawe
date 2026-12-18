-- 0020: M39 D6: a governed people change is checked when it's applied, fenced against stale workers.
--
-- `apply_people_change` gains the write intent's fence. A run-backed change (one with a run)
-- applies only if the caller still owns its intent, for the step's generation and action, and
-- the intent's lease and deadline haven't passed by `fence_now`, a time the caller read after
-- taking the tenant lock and the intent's row lock. Otherwise `dispatch_fenced`; without the
-- fence, `fence_required`. It also checks the proposer still holds `admin` (`proposer_lost`),
-- reads the latest request by `request_seq` (0019) and refuses a voided one (`approval_void`).
-- An immediate change (no run) is called with the change id alone and applies as before.
--
-- The old one-argument function is dropped, so nothing can call around the fence.

BEGIN;

DROP FUNCTION apply_people_change(uuid);

CREATE FUNCTION apply_people_change(
    change_id uuid,
    fence_job text DEFAULT NULL,
    fence_owner text DEFAULT NULL,
    fence_generation integer DEFAULT NULL,
    fence_now timestamptz DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE
    tenant    uuid;
    c         people_changes%ROWTYPE;
    person    users%ROWTYPE;
    st        steps%ROWTYPE;
    ap        approvals%ROWTYPE;
    decider   users%ROWTYPE;
    job       maintenance_jobs%ROWTYPE;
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

    -- 1b. A run-backed change applies only under its write intent's fence, checked with the
    --     intent's row locked and a time the caller read after both locks (M39 D6). An
    --     immediate change (no run) is applied in its proposer's own request, with no fence.
    --     After the state check, as 0017 orders its codes: a fenced worker records nothing
    --     either way, since every settle is conditional on owning the intent.
    IF c.run_id IS NOT NULL THEN
        IF fence_job IS NULL OR fence_owner IS NULL OR fence_generation IS NULL
            OR fence_now IS NULL THEN
            PERFORM people_refuse('fence_required');
        END IF;
        SELECT s.* INTO st
        FROM runs r
        JOIN plans p ON p.run_id = r.id AND p.version = r.current_plan_version
        JOIN steps s ON s.plan_id = p.id AND s.run_id = r.id
        WHERE r.id = c.run_id AND r.tenant_id = c.tenant_id
          AND s.step_key = 'apply' AND s.tool_name = 'gawe.people.apply'
          AND s.resolved_args ->> 'change_id' = c.id::text;
        IF st.id IS NULL THEN
            PERFORM people_refuse('approval_missing');  -- no step to have approved it
        END IF;
        SELECT * INTO job FROM maintenance_jobs WHERE job_id = fence_job FOR UPDATE;
        IF job.job_id IS NULL
            OR job.run_id <> c.run_id
            OR job.record ->> 'step_id' IS DISTINCT FROM st.step_key
            OR job.record ->> 'action_hash' IS DISTINCT FROM st.action_hash
            OR job.record ->> 'lease_owner' IS DISTINCT FROM fence_owner
            OR job.lease_until IS NULL OR job.lease_until <= fence_now
            OR (job.record ->> 'deadline')::timestamptz <= fence_now
            OR COALESCE(jsonb_typeof(job.record -> 'result'), 'null') <> 'null'
            OR job.continued
            OR COALESCE((job.record -> 'payload' ->> 'generation')::integer, 0)
               <> fence_generation
            OR st.authorization_generation <> fence_generation THEN
            PERFORM people_refuse('dispatch_fenced');
        END IF;
        -- The proposer still governs people: an active person holding admin (D1, D6).
        IF NOT EXISTS (SELECT 1 FROM users u
                       JOIN user_roles ur ON ur.user_id = u.id
                       JOIN roles ro ON ro.id = ur.role_id AND ro.name = 'admin'
                       WHERE u.id = c.proposed_by AND u.tenant_id = c.tenant_id
                         AND u.status = 'active' AND u.kind = 'person') THEN
            PERFORM people_refuse('proposer_lost');
        END IF;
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
        -- The latest request, by its durable order (M39 D3).
        SELECT * INTO ap FROM approvals
        WHERE step_id = st.id
        ORDER BY request_seq DESC LIMIT 1;
        IF NOT FOUND OR ap.decision IS NULL THEN
            PERFORM people_refuse('approval_missing');
        END IF;
        IF ap.decision <> 'approved' THEN
            PERFORM people_refuse('approval_rejected');
        END IF;
        IF ap.voided_at IS NOT NULL THEN
            PERFORM people_refuse('approval_void');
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

-- Pinned to the schema it was created in, as 0017 pins its functions.
DO $$
BEGIN
    EXECUTE format('ALTER FUNCTION apply_people_change(uuid, text, text, integer, timestamptz) '
                   'SET search_path = pg_catalog, %I, pg_temp', current_schema());
END $$;

-- The grants 0017 gave, on the new signature.
REVOKE ALL ON FUNCTION apply_people_change(uuid, text, text, integer, timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION apply_people_change(uuid, text, text, integer, timestamptz) TO gawe_app;

COMMIT;
