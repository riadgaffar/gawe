-- Migration 0017 (M33): authorization revisions, the decider's revision on approvals, the change
-- record and its guards, and apply_people_change's checks, one refusal code at a time.
\set ON_ERROR_STOP on
BEGIN;
CREATE FUNCTION pg_temp.pc_expect_error(stmt text, expected text, label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    BEGIN
        EXECUTE stmt;
    EXCEPTION WHEN OTHERS THEN
        IF SQLSTATE = expected THEN
            RAISE NOTICE 'PASS: %', label;
            RETURN;
        END IF;
        RAISE EXCEPTION 'FAIL: % (expected %, got %: %)', label, expected, SQLSTATE, SQLERRM;
    END;
    RAISE EXCEPTION 'FAIL: % (expected error %, statement succeeded)', label, expected;
END $$;
CREATE FUNCTION pg_temp.pc_check(ok boolean, label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF ok IS NOT TRUE THEN
        RAISE EXCEPTION 'FAIL: %', label;
    END IF;
    RAISE NOTICE 'PASS: %', label;
END $$;
-- Runs one statement as gawe_app: 'ok' or the expected SQLSTATE.
CREATE FUNCTION pg_temp.pc_as_app(stmt text, expected text, label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    SET LOCAL ROLE gawe_app;
    BEGIN
        EXECUTE stmt;
    EXCEPTION WHEN OTHERS THEN
        RESET ROLE;
        IF expected = 'ok' THEN
            RAISE EXCEPTION 'FAIL: % (unexpected error %: %)', label, SQLSTATE, SQLERRM;
        ELSIF SQLSTATE = expected THEN
            RAISE NOTICE 'PASS: %', label;
            RETURN;
        END IF;
        RAISE EXCEPTION 'FAIL: % (expected %, got %: %)', label, expected, SQLSTATE, SQLERRM;
    END;
    RESET ROLE;
    IF expected = 'ok' THEN
        RAISE NOTICE 'PASS: %', label;
    ELSE
        RAISE EXCEPTION 'FAIL: % (expected error %, but the statement succeeded)', label, expected;
    END IF;
END $$;
CREATE FUNCTION pg_temp.pc_rev(who uuid) RETURNS bigint LANGUAGE sql AS $$
    SELECT auth_revision FROM users WHERE id = who
$$;
-- Proposes a change as the API does (as gawe_app): base from the person now, a run id when it
-- needs approval.
CREATE FUNCTION pg_temp.pc_change(cid uuid, k text, subj uuid, mail text, added text[],
                                  removed text[], proposer uuid
                                      DEFAULT '00000000-0000-0000-0000-0000000033b1',
                                  tenant uuid DEFAULT '00000000-0000-0000-0000-0000000033a1')
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    needs boolean := k IN ('invite', 'enable') OR cardinality(added) > 0;
BEGIN
    SET LOCAL ROLE gawe_app;
    INSERT INTO people_changes (id, tenant_id, subject, email, kind, roles_added, roles_removed,
                                base_revision, proposed_by, source, run_id)
    VALUES (cid, tenant, subj, mail, k, added, removed,
            (SELECT auth_revision FROM users WHERE id = subj), proposer, 'api',
            CASE WHEN needs THEN gen_random_uuid() END);
    RESET ROLE;
END $$;
-- Creates the change's run, plan, step `apply` and an undecided approval. Returns the approval.
CREATE FUNCTION pg_temp.pc_bind(cid uuid, requester uuid DEFAULT NULL) RETURNS uuid
LANGUAGE plpgsql AS $$
DECLARE
    c people_changes%ROWTYPE;
    plan uuid := gen_random_uuid();
    step uuid := gen_random_uuid();
    appr uuid := gen_random_uuid();
BEGIN
    SELECT * INTO c FROM people_changes WHERE id = cid;
    INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, current_plan_version)
    VALUES (c.run_id, c.tenant_id, coalesce(c.proposed_by, requester), 'people change', 'people', 1);
    INSERT INTO plans (id, run_id, version, steps, planner_model)
    VALUES (plan, c.run_id, 1, '[]'::jsonb, 'server');
    INSERT INTO steps (id, run_id, plan_id, step_key, tool_name, tool_version, args_template,
                       resolved_args, action_hash)
    VALUES (step, c.run_id, plan, 'apply', 'gawe.people.apply', '1.0.0', '{}'::jsonb,
            jsonb_build_object('change_id', cid), repeat('c', 64));
    INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, expires_at)
    VALUES (appr, step, repeat('c', 64), 'security_admin',
            coalesce(requester, c.proposed_by), now() + interval '1 hour');
    RETURN appr;
END $$;
CREATE FUNCTION pg_temp.pc_decide(appr uuid, decider uuid, verdict text DEFAULT 'approved',
                                  at timestamptz DEFAULT now()) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    SET LOCAL ROLE gawe_app;
    UPDATE approvals SET decided_by = decider, decision = verdict, decided_at = at
    WHERE id = appr;
    RESET ROLE;
END $$;
-- M39 (0020): the run's write intent for step `apply`, its lease held by `owner`, created once.
-- Returns its job id. A run-backed change applies only under this fence.
CREATE FUNCTION pg_temp.pc_intent(cid uuid) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    c people_changes%ROWTYPE;
    jid text;
BEGIN
    SELECT * INTO c FROM people_changes WHERE id = cid;
    jid := encode(sha256(convert_to('intent:' || c.run_id::text, 'UTF8')), 'hex');
    IF NOT EXISTS (SELECT 1 FROM runs WHERE id = c.run_id) THEN
        RETURN jid;  -- no run, so no step and no intent: the function says which is missing
    END IF;
    INSERT INTO maintenance_jobs (job_id, tenant_id, run_id, revision, due_at, lease_until,
                                  record)
    VALUES (jid, c.tenant_id, c.run_id, 1, now(), now() + interval '30 seconds',
            jsonb_build_object('job_id', jid, 'kind', 'write_readback',
                'tenant_id', c.tenant_id, 'run_id', c.run_id, 'plan_version', 1,
                'step_id', 'apply', 'action_hash', repeat('c', 64), 'operation_key', 'k',
                'created_at', now(), 'deadline', now() + interval '1 hour', 'due_at', now(),
                'payload', '{}'::jsonb, 'revision', 1, 'continued', false,
                'lease_owner', 'owner', 'lease_until', now() + interval '30 seconds'))
    ON CONFLICT (job_id) DO NOTHING;
    RETURN jid;
END $$;
-- Calls apply_people_change as gawe_app: 'ok' or the refusal code expected. A run-backed change
-- is called under its intent's fence (0020); an immediate one with the change id alone.
CREATE FUNCTION pg_temp.pc_apply(cid uuid, expected text, label text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    jid text;
BEGIN
    IF (SELECT run_id FROM people_changes WHERE id = cid) IS NOT NULL THEN
        jid := pg_temp.pc_intent(cid);
    END IF;
    SET LOCAL ROLE gawe_app;
    BEGIN
        IF jid IS NULL THEN
            PERFORM apply_people_change(cid);
        ELSE
            PERFORM apply_people_change(cid, jid, 'owner', 0, now());
        END IF;
    EXCEPTION WHEN OTHERS THEN
        RESET ROLE;
        IF expected <> 'ok' AND SQLSTATE = 'GP001' AND SQLERRM = expected THEN
            RAISE NOTICE 'PASS: %', label;
            RETURN;
        END IF;
        RAISE EXCEPTION 'FAIL: % (expected %, got %: %)', label, expected, SQLSTATE, SQLERRM;
    END;
    RESET ROLE;
    IF expected <> 'ok' THEN
        RAISE EXCEPTION 'FAIL: % (expected %, but it applied)', label, expected;
    END IF;
    RAISE NOTICE 'PASS: %', label;
END $$;

-- Tenant 1: an admin, two security_admins, a case manager, a service, a disabled person and an
-- invited one. Tenant 2: one person holding both governing roles, and one holding none.
INSERT INTO tenants (id, name) VALUES
    ('00000000-0000-0000-0000-0000000033a1', 'people-tenant-1'),
    ('00000000-0000-0000-0000-0000000033a2', 'people-tenant-2');
INSERT INTO users (id, tenant_id, email, kind, status) VALUES
    ('00000000-0000-0000-0000-0000000033b1', '00000000-0000-0000-0000-0000000033a1', 'adm@synthetic.test', 'person', 'active'),
    ('00000000-0000-0000-0000-0000000033b2', '00000000-0000-0000-0000-0000000033a1', 'sec@synthetic.test', 'person', 'active'),
    ('00000000-0000-0000-0000-0000000033b3', '00000000-0000-0000-0000-0000000033a1', 'sec2@synthetic.test', 'person', 'active'),
    ('00000000-0000-0000-0000-0000000033b4', '00000000-0000-0000-0000-0000000033a1', 'tgt@synthetic.test', 'person', 'active'),
    ('00000000-0000-0000-0000-0000000033b5', '00000000-0000-0000-0000-0000000033a1', NULL, 'service', 'active'),
    ('00000000-0000-0000-0000-0000000033b6', '00000000-0000-0000-0000-0000000033a1', 'dis@synthetic.test', 'person', 'disabled'),
    ('00000000-0000-0000-0000-0000000033b7', '00000000-0000-0000-0000-0000000033a1', 'inv@synthetic.test', 'person', 'invited'),
    ('00000000-0000-0000-0000-0000000033c1', '00000000-0000-0000-0000-0000000033a2', 'both@synthetic.test', 'person', 'active'),
    ('00000000-0000-0000-0000-0000000033c2', '00000000-0000-0000-0000-0000000033a2', 'none@synthetic.test', 'person', 'active');
INSERT INTO roles (id, tenant_id, name) VALUES
    ('00000000-0000-0000-0000-0000000033d1', '00000000-0000-0000-0000-0000000033a1', 'admin'),
    ('00000000-0000-0000-0000-0000000033d2', '00000000-0000-0000-0000-0000000033a1', 'security_admin'),
    ('00000000-0000-0000-0000-0000000033d3', '00000000-0000-0000-0000-0000000033a1', 'case_manager'),
    ('00000000-0000-0000-0000-0000000033d5', '00000000-0000-0000-0000-0000000033a2', 'admin'),
    ('00000000-0000-0000-0000-0000000033d6', '00000000-0000-0000-0000-0000000033a2', 'security_admin');
INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b1', '00000000-0000-0000-0000-0000000033d1'),
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b2', '00000000-0000-0000-0000-0000000033d2'),
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b3', '00000000-0000-0000-0000-0000000033d2'),
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b4', '00000000-0000-0000-0000-0000000033d3'),
    ('00000000-0000-0000-0000-0000000033a2', '00000000-0000-0000-0000-0000000033c1', '00000000-0000-0000-0000-0000000033d5'),
    ('00000000-0000-0000-0000-0000000033a2', '00000000-0000-0000-0000-0000000033c1', '00000000-0000-0000-0000-0000000033d6');

-- ------------------------------------------------------------ grants

SELECT pg_temp.pc_check(
    NOT has_table_privilege('gawe_app', 'user_roles', 'INSERT')
    AND NOT has_table_privilege('gawe_app', 'user_roles', 'DELETE')
    AND NOT has_table_privilege('gawe_app', 'roles', 'INSERT')
    AND NOT has_column_privilege('gawe_app', 'users', 'auth_revision', 'UPDATE')
    AND NOT has_column_privilege('gawe_app', 'people_changes', 'roles_added', 'UPDATE')
    AND NOT has_column_privilege('gawe_app', 'people_changes', 'approval_id', 'UPDATE')
    AND NOT has_column_privilege('gawe_app', 'people_changes', 'subject', 'UPDATE')
    AND NOT has_table_privilege('gawe_app', 'grantable_roles', 'INSERT'),
    'gawe_app has no write on user_roles, roles, the revision, a change''s values or the role list');
SELECT pg_temp.pc_check(
    has_function_privilege('gawe_app',
        'apply_people_change(uuid, text, text, integer, timestamptz)', 'EXECUTE')
    AND has_function_privilege('gawe_app', 'people_lock_tenant(uuid)', 'EXECUTE')
    AND has_function_privilege('gawe_app', 'people_set_grantable_roles(uuid, text[])', 'EXECUTE')
    AND has_column_privilege('gawe_app', 'people_changes', 'state', 'UPDATE')
    AND NOT has_function_privilege('public',
        'apply_people_change(uuid, text, text, integer, timestamptz)', 'EXECUTE')
    AND NOT has_function_privilege('public', 'people_refuse(text)', 'EXECUTE'),
    'gawe_app may call the functions and settle a change; PUBLIC may not');

SELECT pg_temp.pc_check(
    (SELECT bool_and(proconfig = ARRAY[format('search_path=pg_catalog, %s, pg_temp', current_schema())])
     FROM pg_proc WHERE proname IN ('user_roles_auth_revision', 'people_set_grantable_roles',
                                    'people_lock_tenant', 'people_governing_pair',
                                    'apply_people_change'))
    AND (SELECT count(*) FROM pg_proc WHERE prosecdef AND proname LIKE ANY (
            ARRAY['people%', 'apply_people%', 'user_roles_auth%'])) = 4,
    'the owner-rights functions run on a path pinned to their schema, pg_temp last');
SELECT pg_temp.pc_as_app(
    $$SELECT people_set_grantable_roles('00000000-0000-0000-0000-0000000033a1',
        ARRAY['admin', 'security_admin', 'case_manager', 'legal_reviewer', 'old_role'])$$,
    'ok', 'the API writes the grantable roles through the function');
SELECT pg_temp.pc_as_app(
    $$SELECT people_set_grantable_roles('00000000-0000-0000-0000-0000000033a1',
        ARRAY['admin', 'security_admin', 'case_manager', 'legal_reviewer'])$$,
    'ok', 'rewriting the list drops a role no longer known');
SELECT pg_temp.pc_check(
    (SELECT array_agg(name ORDER BY name) FROM grantable_roles
     WHERE tenant_id = '00000000-0000-0000-0000-0000000033a1')
        = ARRAY['admin', 'case_manager', 'legal_reviewer', 'security_admin'],
    'the grantable list is exactly the last one written');
SELECT pg_temp.pc_as_app(
    $$DELETE FROM grantable_roles$$, '42501', 'gawe_app cannot delete grantable roles directly');

-- ------------------------------------------------------------ revisions

DO $$
DECLARE r0 bigint := pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4');
BEGIN
    INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b4',
         '00000000-0000-0000-0000-0000000033d1');
    PERFORM pg_temp.pc_check(pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4') = r0 + 1,
        'a role added moves the revision by one');
    DELETE FROM user_roles WHERE user_id = '00000000-0000-0000-0000-0000000033b4'
        AND role_id = '00000000-0000-0000-0000-0000000033d1';
    PERFORM pg_temp.pc_check(pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4') = r0 + 2,
        'a role removed moves the revision by one');
    UPDATE users SET display_name = 'Target' WHERE id = '00000000-0000-0000-0000-0000000033b4';
    PERFORM pg_temp.pc_check(pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4') = r0 + 2,
        'a display name change leaves the revision');
    UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000033b4';
    UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000033b4';
    PERFORM pg_temp.pc_check(pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4') = r0 + 4,
        'disable then enable moves the revision twice: never back to where it was');
END $$;

INSERT INTO users (id, tenant_id, email, kind, status) VALUES
    ('00000000-0000-0000-0000-0000000033b8', '00000000-0000-0000-0000-0000000033a1',
     'first@synthetic.test', 'person', 'invited');
SELECT pg_temp.pc_as_app(
    $$UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000033b8'$$,
    'ok', 'the first sign-in (invited to active) is the application''s');
SELECT pg_temp.pc_check(pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b8') = 1,
    'the first sign-in moves the revision');

SELECT pg_temp.pc_as_app(
    $$UPDATE users SET auth_revision = 99 WHERE id = '00000000-0000-0000-0000-0000000033b4'$$,
    '42501', 'gawe_app cannot set a revision');
SELECT pg_temp.pc_expect_error(
    $$UPDATE users SET auth_revision = 0 WHERE id = '00000000-0000-0000-0000-0000000033b4'$$,
    '42501', 'nobody sets a revision by statement, the owner included');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b4',
         '00000000-0000-0000-0000-0000000033d1')$$,
    '42501', 'gawe_app cannot grant a role directly');
SELECT pg_temp.pc_as_app(
    $$DELETE FROM user_roles WHERE user_id = '00000000-0000-0000-0000-0000000033b2'$$,
    '42501', 'gawe_app cannot remove a role directly');
SELECT pg_temp.pc_as_app(
    $$UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000033b4'$$,
    '42501', 'gawe_app cannot disable someone directly');

-- ------------------------------------------------------------ approvals

SELECT pg_temp.pc_change('00000000-0000-0000-0000-0000000033e1', 'roles',
    '00000000-0000-0000-0000-0000000033b4', NULL, ARRAY['legal_reviewer'], '{}');
SELECT pg_temp.pc_bind('00000000-0000-0000-0000-0000000033e1');

SELECT pg_temp.pc_as_app(
    $$INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at,
                             decided_by, decision, decided_at)
      SELECT a.step_id, a.action_hash, 'security_admin', a.requested_by, a.expires_at,
             '00000000-0000-0000-0000-0000000033b2', 'approved', now()
      FROM approvals a JOIN steps s ON s.id = a.step_id
      WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'$$,
    '42501', 'forged insert: an approval inserted already decided');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at, decided_by)
      SELECT a.step_id, a.action_hash, 'security_admin', a.requested_by, a.expires_at,
             '00000000-0000-0000-0000-0000000033b2'
      FROM approvals a JOIN steps s ON s.id = a.step_id
      WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'$$,
    '42501', 'forged insert: an approval inserted with a decider');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at, decided_at)
      SELECT a.step_id, a.action_hash, 'security_admin', a.requested_by, a.expires_at, now()
      FROM approvals a JOIN steps s ON s.id = a.step_id
      WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'$$,
    '42501', 'forged insert: an approval inserted with a decision time');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at, decider_revision)
      SELECT a.step_id, a.action_hash, 'security_admin', a.requested_by, a.expires_at, 0
      FROM approvals a JOIN steps s ON s.id = a.step_id
      WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'$$,
    '42501', 'forged insert: an approval inserted with a decider_revision');


SELECT pg_temp.pc_as_app(
    $$UPDATE approvals SET decider_revision = 7 WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1')$$,
    '42501', 'forged update: decider_revision set by hand while undecided');
SELECT pg_temp.pc_as_app(
    $$UPDATE approvals SET decided_by = '00000000-0000-0000-0000-0000000033b2',
                           decision = 'approved', decided_at = now(), decider_revision = 999
      WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1')$$,
    'ok', 'deciding with a supplied decider_revision');
SELECT pg_temp.pc_check(
    (SELECT decider_revision FROM approvals WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'))
        = pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b2'),
    'the supplied decider_revision is overwritten with the decider''s own');
SELECT pg_temp.pc_as_app(
    $$UPDATE approvals SET decider_revision = decider_revision + 1 WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1')$$,
    '42501', 'forged update: decider_revision changed after deciding');
SELECT pg_temp.pc_as_app(
    $$UPDATE approvals SET decision = 'rejected' WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1')$$,
    '42501', 'forged update: the decision changed after deciding');
SELECT pg_temp.pc_as_app(
    $$UPDATE approvals SET decided_by = '00000000-0000-0000-0000-0000000033b3' WHERE id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1')$$,
    '42501', 'forged update: the decider changed after deciding');

SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000033e1', 'ok',
    'an approved role grant applies');
SELECT pg_temp.pc_check(
    EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
            WHERE ur.user_id = '00000000-0000-0000-0000-0000000033b4' AND r.name = 'legal_reviewer')
    AND (SELECT state = 'applied' AND approval_id = (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1') AND settled_at IS NOT NULL
         FROM people_changes WHERE id = '00000000-0000-0000-0000-0000000033e1'),
    'the role is held, the change is applied and names the approval used');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000033e1', 'already_applied',
    'a second apply refused already_applied');

-- ------------------------------------------------------------ people_changes inserts

SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, state, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', 'applied', now())$$,
    '42501', 'forged insert: a change inserted applied');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, state, code, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', 'superseded', 'person_changed', now())$$,
    '42501', 'forged insert: a change inserted superseded');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, approval_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', (SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id WHERE s.resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000033e1'))$$,
    '42501', 'forged insert: a change inserted with an approval');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, code)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', 'no_change')$$,
    '42501', 'forged insert: a change inserted with a code');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', now())$$,
    '42501', 'forged insert: a change inserted settled');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision, source)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0, 'operator')$$,
    '42501', 'forged insert: the application cannot record an operator change');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, base_revision,
                                  proposed_by, source)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['admin'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api')$$,
    '23514', 'an API addition without a run refused');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_removed, base_revision,
                                  proposed_by, source, run_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['case_manager'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', gen_random_uuid())$$,
    '23514', 'an API removal with a run refused');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, base_revision,
                                  proposed_by, source, run_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['legal_reviewer', 'admin'], 0,
              '00000000-0000-0000-0000-0000000033b1', 'api', gen_random_uuid())$$,
    '23514', 'roles recorded unsorted refused');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, base_revision, proposed_by, source)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', 0,
              '00000000-0000-0000-0000-0000000033b1', 'api')$$,
    '23514', 'a roles change with nothing added or removed refused');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, kind, proposed_by, source, run_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1', 'invite',
              '00000000-0000-0000-0000-0000000033b1', 'api', gen_random_uuid())$$,
    '23514', 'an invite without an email refused');

-- Operator rows, as the database owner: recorded applied, without a run.
DO $$
BEGIN
    INSERT INTO people_changes (id, tenant_id, subject, email, kind, roles_added, source, state, settled_at)
    VALUES ('00000000-0000-0000-0000-0000000033f1', '00000000-0000-0000-0000-0000000033a1',
            '00000000-0000-0000-0000-0000000033b7', 'inv@synthetic.test', 'invite',
            ARRAY['case_manager'], 'operator', 'applied', now());
    INSERT INTO people_changes (id, tenant_id, subject, kind, base_revision, source, state, settled_at)
    VALUES ('00000000-0000-0000-0000-0000000033f2', '00000000-0000-0000-0000-0000000033a1',
            '00000000-0000-0000-0000-0000000033b6', 'enable', 1, 'operator', 'applied', now());
    INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, base_revision, source, state, settled_at)
    VALUES ('00000000-0000-0000-0000-0000000033f3', '00000000-0000-0000-0000-0000000033a1',
            '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['admin'], 3, 'operator', 'applied', now());
    RAISE NOTICE 'PASS: operator invite, enable and grant recorded applied without a run';
END $$;
SELECT pg_temp.pc_expect_error(
    $$INSERT INTO people_changes (id, tenant_id, subject, email, kind, roles_added, source, state, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b7', 'inv@synthetic.test', 'invite',
              ARRAY['case_manager'], 'api', 'applied', now())$$,
    '23514', 'the same invite recorded as source api, without a run, refused');
SELECT pg_temp.pc_expect_error(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, base_revision, source, state, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b6', 'enable', 1, 'api', 'applied', now())$$,
    '23514', 'the same enable recorded as source api, without a run, refused');
SELECT pg_temp.pc_expect_error(
    $$INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, base_revision, source, state, settled_at)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
              '00000000-0000-0000-0000-0000000033b4', 'roles', ARRAY['admin'], 3, 'api', 'applied', now())$$,
    '23514', 'the same grant recorded as source api, without a run, refused');

-- One open invite per email.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-0000000033e2', 'invite', NULL,
    'dup@synthetic.test', '{}', '{}');
SELECT pg_temp.pc_as_app(
    $$INSERT INTO people_changes (id, tenant_id, email, kind, proposed_by, source, run_id)
      VALUES ('00000000-0000-0000-0000-0000000033e3', '00000000-0000-0000-0000-0000000033a1',
              'DUP@Synthetic.test', 'invite', '00000000-0000-0000-0000-0000000033b1', 'api',
              gen_random_uuid())$$,
    '23505', 'a second open invite for one email (any case) refused');

-- ------------------------------------------------------------ the state trigger

SELECT pg_temp.pc_as_app(
    $$UPDATE people_changes SET state = 'applied', settled_at = now()
      WHERE id = '00000000-0000-0000-0000-0000000033e2'$$,
    '42501', 'gawe_app cannot mark a change applied');
SELECT pg_temp.pc_as_app(
    $$UPDATE people_changes SET state = 'cancelled', code = 'orphan_no_run', settled_at = now()
      WHERE id = '00000000-0000-0000-0000-0000000033e2'$$,
    'ok', 'gawe_app settles a change cancelled');
SELECT pg_temp.pc_as_app(
    $$UPDATE people_changes SET state = 'proposed', code = NULL, settled_at = NULL
      WHERE id = '00000000-0000-0000-0000-0000000033e2'$$,
    '42501', 'a settled change never moves back');
SELECT pg_temp.pc_as_app(
    $$UPDATE people_changes SET code = 'other' WHERE id = '00000000-0000-0000-0000-0000000033e2'$$,
    '42501', 'a settled change''s code never changes');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000033e2', 'not_proposed',
    'a cancelled change refused not_proposed');

SELECT pg_temp.pc_change('00000000-0000-0000-0000-0000000033e4', 'roles',
    '00000000-0000-0000-0000-0000000033b4', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_as_app(
    $$UPDATE people_changes SET roles_added = ARRAY['admin']
      WHERE id = '00000000-0000-0000-0000-0000000033e4'$$,
    '42501', 'gawe_app cannot change a change''s values');
SELECT pg_temp.pc_expect_error(
    $$UPDATE people_changes SET roles_added = ARRAY['admin']
      WHERE id = '00000000-0000-0000-0000-0000000033e4'$$,
    '42501', 'nobody changes a change''s values, the owner included');
SELECT pg_temp.pc_expect_error(
    $$UPDATE people_changes SET run_id = gen_random_uuid()
      WHERE id = '00000000-0000-0000-0000-0000000033e4'$$,
    '42501', 'nobody changes a change''s run');
SELECT pg_temp.pc_expect_error(
    $$UPDATE people_changes SET base_revision = base_revision + 1
      WHERE id = '00000000-0000-0000-0000-0000000033e4'$$,
    '42501', 'nobody changes a change''s base');

-- ------------------------------------------------------------ approval checks, one code each

-- approval_required: an operator row left proposed that needs approval has no run to check.
INSERT INTO people_changes (id, tenant_id, subject, kind, base_revision, source)
VALUES ('00000000-0000-0000-0000-0000000033e5', '00000000-0000-0000-0000-0000000033a1',
        '00000000-0000-0000-0000-0000000033b6', 'enable', 1, 'operator');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000033e5', 'approval_required',
    'an addition with no run refused approval_required');

-- approval_missing: no run; the step names another change; the approval undecided.
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000033e4', 'approval_missing',
    'an addition whose run doesn''t exist refused approval_missing');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003401', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_bind('00000000-0000-0000-0000-000000003401');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003401', 'approval_missing',
    'an addition with its approval undecided refused approval_missing');
-- Decided, so only the step's binding is left to refuse it.
SELECT pg_temp.pc_decide((SELECT a.id FROM approvals a JOIN steps s ON s.id = a.step_id
    WHERE s.run_id = (SELECT run_id FROM people_changes
                      WHERE id = '00000000-0000-0000-0000-000000003401')),
    '00000000-0000-0000-0000-0000000033b2');
UPDATE steps SET resolved_args = '{"change_id": "00000000-0000-0000-0000-0000000033e4"}'
WHERE resolved_args ->> 'change_id' = '00000000-0000-0000-0000-000000003401';
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003401', 'approval_missing',
    'a decided step whose arguments name another change refused approval_missing');
-- Decided, but the approved step isn't the server's `apply` step of the people tool.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-0000000034f1', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-0000000034f1'),
    '00000000-0000-0000-0000-0000000033b2');
UPDATE steps SET step_key = 'other'
WHERE resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000034f1';
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000034f1', 'approval_missing',
    'a decided approval on another step of the run refused approval_missing');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-0000000034f2', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-0000000034f2'),
    '00000000-0000-0000-0000-0000000033b2');
UPDATE steps SET tool_name = 'gawe.settings.apply'
WHERE resolved_args ->> 'change_id' = '00000000-0000-0000-0000-0000000034f2';
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-0000000034f2', 'approval_missing',
    'a decided approval on another tool''s step refused approval_missing');

-- approval_rejected
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003402', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003402'),
    '00000000-0000-0000-0000-0000000033b2', 'rejected');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003402', 'approval_rejected',
    'a rejected approval refused approval_rejected');

-- approval_mismatch: another action hash; another approver role.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003403', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
DO $$
DECLARE a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003403');
BEGIN
    UPDATE approvals SET action_hash = repeat('d', 64) WHERE id = a;
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
END $$;
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003403', 'approval_mismatch',
    'an approval for another action hash refused approval_mismatch');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003404', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
DO $$
DECLARE a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003404');
BEGIN
    UPDATE approvals SET approver_role = 'legal_reviewer' WHERE id = a;
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
END $$;
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003404', 'approval_mismatch',
    'an approval by another role refused approval_mismatch');

-- approval_expired: decided in time but not applied in time; decided after expiry.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003405', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
DO $$
DECLARE a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003405');
BEGIN
    UPDATE approvals SET requested_at = now() - interval '2 hours',
                         expires_at = now() - interval '1 hour' WHERE id = a;
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2', 'approved',
                              now() - interval '90 minutes');
END $$;
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003405', 'approval_expired',
    'an approval not used within its lifetime refused approval_expired');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003406', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
DO $$
DECLARE a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003406');
BEGIN
    UPDATE approvals SET requested_at = now() - interval '2 hours',
                         expires_at = now() - interval '1 hour' WHERE id = a;
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
END $$;
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003406', 'approval_expired',
    'an approval decided after it expired refused approval_expired');

-- self_approval: the decider is the subject; the decider is the proposer.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003407', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003407'),
    '00000000-0000-0000-0000-0000000033b3');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003407', 'self_approval',
    'an approval decided by the subject refused self_approval');
-- (M39, 0020: the proposer must still be an admin, so the admin proposes and decides.)
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003408', 'roles',
    '00000000-0000-0000-0000-0000000033b4', NULL, ARRAY['legal_reviewer', 'security_admin'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003408',
    '00000000-0000-0000-0000-0000000033b2'), '00000000-0000-0000-0000-0000000033b1');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003408', 'self_approval',
    'an approval decided by the proposer refused self_approval');

-- approval_void: the decider disabled then enabled; their role removed then restored; an
-- unrelated role granted to them.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003409', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003409'),
    '00000000-0000-0000-0000-0000000033b2');
UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000033b2';
UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000033b2';
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003409', 'approval_void',
    'the decider disabled then enabled refused approval_void');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340a', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-00000000340a'),
    '00000000-0000-0000-0000-0000000033b2');
DELETE FROM user_roles WHERE user_id = '00000000-0000-0000-0000-0000000033b2'
    AND role_id = '00000000-0000-0000-0000-0000000033d2';
INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b2',
     '00000000-0000-0000-0000-0000000033d2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340a', 'approval_void',
    'the decider''s role removed then restored refused approval_void');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340b', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-00000000340b'),
    '00000000-0000-0000-0000-0000000033b2');
INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
    ('00000000-0000-0000-0000-0000000033a1', '00000000-0000-0000-0000-0000000033b2',
     '00000000-0000-0000-0000-0000000033d3');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340b', 'approval_void',
    'an unrelated role granted to the decider refused approval_void');

-- approval_reused: an approval already recorded against another change.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340c', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
DO $$
DECLARE a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-00000000340c');
BEGIN
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
    INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, base_revision, source,
                                state, settled_at, approval_id)
    VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000033a1',
            '00000000-0000-0000-0000-0000000033b3', 'roles', ARRAY['case_manager'], 0,
            'operator', 'applied', now(), a);
END $$;
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340c', 'approval_reused',
    'an approval already used by another change refused approval_reused');

-- ------------------------------------------------------------ the base and the guards

-- person_changed: the person moved since the proposal; an invited email that now exists.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340d', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-00000000340d'),
    '00000000-0000-0000-0000-0000000033b2');
UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000033b3';
UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000033b3';
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340d', 'person_changed',
    'a person changed since the proposal refused person_changed');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340e', 'invite', NULL,
    'late@synthetic.test', ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-00000000340e'),
    '00000000-0000-0000-0000-0000000033b2');
INSERT INTO users (tenant_id, email, kind, status) VALUES
    ('00000000-0000-0000-0000-0000000033a1', 'Late@Synthetic.test', 'person', 'invited');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340e', 'person_changed',
    'an invited email that appeared meanwhile refused person_changed');

-- unknown_role
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000340f', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['made_up'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-00000000340f'),
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000340f', 'unknown_role',
    'a role nothing uses refused unknown_role');

-- not_a_person
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003410', 'disable',
    '00000000-0000-0000-0000-0000000033b5', NULL, '{}', '{}');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003410', 'not_a_person',
    'a service refused not_a_person');

-- no_change: removing a role the person doesn't hold.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003411', 'roles',
    '00000000-0000-0000-0000-0000000033b1', NULL, '{}', ARRAY['legal_reviewer']);
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003411', 'no_change',
    'a change that does nothing refused no_change');
SELECT pg_temp.pc_check(
    (SELECT state FROM people_changes WHERE id = '00000000-0000-0000-0000-000000003411') = 'proposed',
    'a refused apply changes nothing: the change is still proposed for the engine to settle');

-- ------------------------------------------------------------ applying

-- A new invite: the person is created only now, invited, with the roles.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003412', 'invite', NULL,
    'new@synthetic.test', ARRAY['legal_reviewer'], '{}');
SELECT pg_temp.pc_check(NOT EXISTS (SELECT 1 FROM users WHERE email = 'new@synthetic.test'),
    'a proposed invite creates nobody');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003412'),
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003412', 'ok', 'an approved invite applies');
SELECT pg_temp.pc_check(
    (SELECT u.status = 'invited' AND u.id = c.subject AND c.state = 'applied'
            AND EXISTS (SELECT 1 FROM user_roles ur JOIN roles r ON r.id = ur.role_id
                        WHERE ur.user_id = u.id AND r.name = 'legal_reviewer')
     FROM users u JOIN people_changes c ON c.id = '00000000-0000-0000-0000-000000003412'
     WHERE u.email = 'new@synthetic.test'),
    'the invited person exists, holds the role, and the change names them');

-- A re-invite of someone invited and never linked.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003413', 'invite',
    '00000000-0000-0000-0000-0000000033b7', 'inv@synthetic.test', ARRAY['legal_reviewer'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003413'),
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003413', 'ok', 'a re-invite applies');

-- Enable: a disabled person who never linked is invited again.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003414', 'enable',
    '00000000-0000-0000-0000-0000000033b6', NULL, '{}', '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003414'),
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003414', 'ok', 'an approved enable applies');
SELECT pg_temp.pc_check(
    (SELECT status FROM users WHERE id = '00000000-0000-0000-0000-0000000033b6') = 'invited',
    'an enabled person who never linked is invited again');

-- A removal applies at once, without an approval.
DO $$
DECLARE
    r0 bigint := pg_temp.pc_rev('00000000-0000-0000-0000-0000000033b4');
    r1 bigint;
BEGIN
    PERFORM pg_temp.pc_change('00000000-0000-0000-0000-000000003415', 'roles',
        '00000000-0000-0000-0000-0000000033b4', NULL, '{}', ARRAY['case_manager']);
    SET LOCAL ROLE gawe_app;
    r1 := apply_people_change('00000000-0000-0000-0000-000000003415');
    RESET ROLE;
    PERFORM pg_temp.pc_check(r1 = r0 + 1
        AND (SELECT state = 'applied' AND approval_id IS NULL
             FROM people_changes WHERE id = '00000000-0000-0000-0000-000000003415'),
        'a removal applies without an approval and returns the new revision');
END $$;

-- A disable applies at once and ends the person's sessions.
INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
    (repeat('5', 64), '00000000-0000-0000-0000-0000000033a1',
     '00000000-0000-0000-0000-0000000033b4', now() + interval '1 hour');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003416', 'disable',
    '00000000-0000-0000-0000-0000000033b4', NULL, '{}', '{}');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003416', 'ok', 'a disable applies at once');
SELECT pg_temp.pc_check(
    (SELECT status FROM users WHERE id = '00000000-0000-0000-0000-0000000033b4') = 'disabled'
    AND (SELECT revoked_at IS NOT NULL FROM sessions WHERE token_sha256 = repeat('5', 64)),
    'the disabled person''s sessions are revoked');

-- ------------------------------------------------------------ the governing pair

SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003417', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, '{}', ARRAY['security_admin']);
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003417', 'ok',
    'removing one of two security_admins applies');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003418', 'roles',
    '00000000-0000-0000-0000-0000000033b2', NULL, '{}', ARRAY['security_admin']);
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003418', 'no_governing_pair',
    'removing the last other security_admin refused no_governing_pair');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003419', 'disable',
    '00000000-0000-0000-0000-0000000033b1', NULL, '{}', '{}',
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-000000003419', 'no_governing_pair',
    'disabling the only admin refused no_governing_pair');
SELECT pg_temp.pc_check(
    (SELECT status FROM users WHERE id = '00000000-0000-0000-0000-0000000033b1') = 'active',
    'a refused change leaves the person as they were');
SELECT pg_temp.pc_change('00000000-0000-0000-0000-00000000341a', 'disable',
    '00000000-0000-0000-0000-0000000033c2', NULL, '{}', '{}',
    '00000000-0000-0000-0000-0000000033c1', '00000000-0000-0000-0000-0000000033a2');
SELECT pg_temp.pc_apply('00000000-0000-0000-0000-00000000341a', 'no_governing_pair',
    'one person holding both roles isn''t a pair: no governed change applies');

-- ------------------------------------------------------------ the fence and the proposer (0020)

-- Calls the function with the fence given, as gawe_app: 'ok' or the refusal code expected.
CREATE FUNCTION pg_temp.pc_fenced(cid uuid, owner text, generation integer, at timestamptz,
                                  expected text, label text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    jid text := pg_temp.pc_intent(cid);
BEGIN
    SET LOCAL ROLE gawe_app;
    BEGIN
        PERFORM apply_people_change(cid, jid, owner, generation, at);
    EXCEPTION WHEN OTHERS THEN
        RESET ROLE;
        IF expected <> 'ok' AND SQLSTATE = 'GP001' AND SQLERRM = expected THEN
            RAISE NOTICE 'PASS: %', label;
            RETURN;
        END IF;
        RAISE EXCEPTION 'FAIL: % (expected %, got %: %)', label, expected, SQLSTATE, SQLERRM;
    END;
    RESET ROLE;
    IF expected <> 'ok' THEN
        RAISE EXCEPTION 'FAIL: % (expected %, but it applied)', label, expected;
    END IF;
    RAISE NOTICE 'PASS: %', label;
END $$;

SELECT pg_temp.pc_check(to_regprocedure('apply_people_change(uuid)') IS NULL,
    'the one-argument function is gone: nothing calls around the fence');

-- An approved change to add a role, proposed by the admin and approved by a security_admin.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003420', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['case_manager'], '{}');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003420'),
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_intent('00000000-0000-0000-0000-000000003420');
DO $$
BEGIN
    SET LOCAL ROLE gawe_app;
    PERFORM apply_people_change('00000000-0000-0000-0000-000000003420');
    RAISE EXCEPTION 'FAIL: a run-backed change applied without its fence';
EXCEPTION WHEN SQLSTATE 'GP001' THEN
    RESET ROLE;
    PERFORM pg_temp.pc_check(SQLERRM = 'fence_required',
        'a run-backed change called without its fence is refused fence_required');
END $$;
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'someone else', 0, now(),
    'dispatch_fenced', 'another lease owner is refused dispatch_fenced');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'owner', 1, now(),
    'dispatch_fenced', 'another generation is refused dispatch_fenced');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'owner', 0,
    now() + interval '31 seconds', 'dispatch_fenced',
    'a time past the lease, read after the locks, is refused dispatch_fenced');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'owner', 0,
    now() + interval '2 hours', 'dispatch_fenced', 'a time past the deadline is refused');
UPDATE maintenance_jobs SET record = record || '{"result": {"outcome": "unknown"}}'::jsonb
 WHERE job_id = pg_temp.pc_intent('00000000-0000-0000-0000-000000003420');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'owner', 0, now(),
    'dispatch_fenced', 'an intent with a result is refused dispatch_fenced');
UPDATE maintenance_jobs SET record = record - 'result'
 WHERE job_id = pg_temp.pc_intent('00000000-0000-0000-0000-000000003420');
SELECT pg_temp.pc_check(
    (SELECT state = 'proposed' FROM people_changes
      WHERE id = '00000000-0000-0000-0000-000000003420'),
    'a fenced call applies nothing');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003420', 'owner', 0, now(), 'ok',
    'under a fence that holds, the change applies');

-- The proposer no longer an admin (a security_admin here): refused proposer_lost, before any
-- check of the approval (D1's precedence; here it would also be a self-approval).
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003421', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['legal_reviewer'], '{}',
    '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_decide(pg_temp.pc_bind('00000000-0000-0000-0000-000000003421',
    '00000000-0000-0000-0000-0000000033b1'), '00000000-0000-0000-0000-0000000033b2');
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003421', 'owner', 0, now(),
    'proposer_lost', 'a proposer who no longer holds admin is refused proposer_lost');

-- A voided approval never authorizes (0019): approval_void.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003422', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['legal_reviewer'], '{}');
DO $$
DECLARE
    a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003422');
BEGIN
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
    UPDATE approvals SET voided_at = now(), void_reason = 'approver_lost' WHERE id = a;
END $$;
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003422', 'owner', 0, now(),
    'approval_void', 'a voided latest approval is refused approval_void');

-- The latest request is the one with the highest request_seq, whatever its time.
SELECT pg_temp.pc_change('00000000-0000-0000-0000-000000003423', 'roles',
    '00000000-0000-0000-0000-0000000033b3', NULL, ARRAY['legal_reviewer'], '{}');
DO $$
DECLARE
    a uuid := pg_temp.pc_bind('00000000-0000-0000-0000-000000003423');
    later uuid := gen_random_uuid();
BEGIN
    PERFORM pg_temp.pc_decide(a, '00000000-0000-0000-0000-0000000033b2');
    INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, requested_at,
                           expires_at)
    SELECT later, step_id, action_hash, approver_role, requested_by,
           requested_at - interval '1 minute', expires_at
      FROM approvals WHERE id = a;
    PERFORM pg_temp.pc_decide(later, '00000000-0000-0000-0000-0000000033b2', 'rejected');
    PERFORM pg_temp.pc_check(
        (SELECT request_seq FROM approvals WHERE id = later)
        > (SELECT request_seq FROM approvals WHERE id = a),
        'a request inserted later is numbered later, though timed earlier');
END $$;
SELECT pg_temp.pc_fenced('00000000-0000-0000-0000-000000003423', 'owner', 0, now(),
    'approval_rejected', 'the latest request by request_seq counts: rejected');

-- ------------------------------------------------------------ the sweep's jobs (S3)

CREATE FUNCTION pg_temp.pc_job(id text, kind text, run uuid) RETURNS jsonb LANGUAGE sql AS $$
    SELECT jsonb_build_object('job_id', id, 'kind', kind,
        'tenant_id', '00000000-0000-0000-0000-0000000033a1', 'run_id', run, 'revision', 0,
        'continued', false, 'created_at', '2026-12-07T00:00:00Z', 'deadline', '2027-01-06T00:00:00Z')
$$;
INSERT INTO maintenance_jobs (job_id, tenant_id, run_id, revision, due_at, record)
VALUES (repeat('e', 64), '00000000-0000-0000-0000-0000000033a1', NULL, 0, now(),
        pg_temp.pc_job(repeat('e', 64), 'people_changes', NULL));
SELECT pg_temp.pc_check(true, 'a people_changes job is tenant-scoped, with no run');
SELECT pg_temp.pc_expect_error(
    $$INSERT INTO maintenance_jobs (job_id, tenant_id, run_id, revision, due_at, record)
      VALUES (repeat('f', 64), '00000000-0000-0000-0000-0000000033a1', NULL, 0, now(),
              pg_temp.pc_job(repeat('f', 64), 'write_readback', NULL))$$,
    '23514', 'run kinds still need their run after the scope check widened');

ROLLBACK;
