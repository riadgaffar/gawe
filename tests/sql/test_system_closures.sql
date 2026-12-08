-- Migration 0018: an approval GAWE closes itself is a rejection with no user as decider, and,
-- like every decision, final. Everything runs in one transaction and is rolled back.
BEGIN;

CREATE FUNCTION pg_temp.sc_expect(stmt text, expected text, label text) RETURNS void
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
    IF expected = 'ok' THEN
        RAISE NOTICE 'PASS: %', label;
        RETURN;
    END IF;
    RAISE EXCEPTION 'FAIL: % (expected error %, statement succeeded)', label, expected;
END $$;

INSERT INTO tenants (id, name) VALUES ('00000000-0000-0000-0000-0000000018a1', 'closures');
INSERT INTO users (id, tenant_id, email) VALUES
    ('00000000-0000-0000-0000-0000000018b1', '00000000-0000-0000-0000-0000000018a1', 'r@closures.test'),
    ('00000000-0000-0000-0000-0000000018b2', '00000000-0000-0000-0000-0000000018a1', 'd@closures.test');
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile) VALUES
    ('00000000-0000-0000-0000-0000000018c1', '00000000-0000-0000-0000-0000000018a1',
     '00000000-0000-0000-0000-0000000018b1', 'o', 'p');
INSERT INTO plans (id, run_id, version, steps, planner_model) VALUES
    ('00000000-0000-0000-0000-0000000018d1', '00000000-0000-0000-0000-0000000018c1', 1,
     '[]'::jsonb, 'server');
INSERT INTO steps (id, run_id, plan_id, step_key, tool_name, tool_version, args_template) VALUES
    ('00000000-0000-0000-0000-0000000018e1', '00000000-0000-0000-0000-0000000018c1',
     '00000000-0000-0000-0000-0000000018d1', 's1', 't', '1.0.0', '{}'::jsonb),
    ('00000000-0000-0000-0000-0000000018e2', '00000000-0000-0000-0000-0000000018c1',
     '00000000-0000-0000-0000-0000000018d1', 's2', 't', '1.0.0', '{}'::jsonb),
    ('00000000-0000-0000-0000-0000000018e3', '00000000-0000-0000-0000-0000000018c1',
     '00000000-0000-0000-0000-0000000018d1', 's3', 't', '1.0.0', '{}'::jsonb);
INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, expires_at) VALUES
    ('00000000-0000-0000-0000-0000000018f1', '00000000-0000-0000-0000-0000000018e1', repeat('a', 64),
     'r', '00000000-0000-0000-0000-0000000018b1', now() + interval '1 hour'),
    ('00000000-0000-0000-0000-0000000018f2', '00000000-0000-0000-0000-0000000018e2', repeat('a', 64),
     'r', '00000000-0000-0000-0000-0000000018b1', now() + interval '1 hour'),
    ('00000000-0000-0000-0000-0000000018f3', '00000000-0000-0000-0000-0000000018e3', repeat('a', 64),
     'r', '00000000-0000-0000-0000-0000000018b1', now() + interval '1 hour');

SELECT pg_temp.sc_expect($$
    UPDATE approvals SET closed_by_system = true, decision = 'rejected', decided_at = now(),
           comment = 'run_cancelled' WHERE id = '00000000-0000-0000-0000-0000000018f1'$$,
    'ok', 'the system closes an approval by rejecting it, with no user');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET closed_by_system = false, decided_by = '00000000-0000-0000-0000-0000000018b2'
     WHERE id = '00000000-0000-0000-0000-0000000018f1'$$,
    '42501', 'a system closure is final: it can''t become a person''s decision');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET closed_by_system = true, decision = 'approved', decided_at = now()
     WHERE id = '00000000-0000-0000-0000-0000000018f2'$$,
    '23514', 'the system never approves');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET closed_by_system = true, decision = 'rejected', decided_at = now(),
           decided_by = '00000000-0000-0000-0000-0000000018b2'
     WHERE id = '00000000-0000-0000-0000-0000000018f2'$$,
    '23514', 'a system closure names no user');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET decision = 'rejected', decided_at = now()
     WHERE id = '00000000-0000-0000-0000-0000000018f2'$$,
    '23514', 'a person''s decision still needs the person');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET closed_by_system = true WHERE id = '00000000-0000-0000-0000-0000000018f3'$$,
    '23514', 'an open approval isn''t closed by the system');
SELECT pg_temp.sc_expect($$
    UPDATE approvals SET decided_by = '00000000-0000-0000-0000-0000000018b2', decision = 'approved',
           decided_at = now() WHERE id = '00000000-0000-0000-0000-0000000018f2'$$,
    'ok', 'a person still decides as before');

ROLLBACK;
