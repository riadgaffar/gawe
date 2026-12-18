-- Migration 0019 (M39): approval order and voiding, an attempt's proof of non-dispatch, the
-- authorization generation, a registered cancel and a run's finished mark. Everything runs in
-- one transaction and is rolled back.
BEGIN;

CREATE FUNCTION pg_temp.al_expect(stmt text, expected text, label text) RETURNS void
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

CREATE FUNCTION pg_temp.al_check(ok boolean, label text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF ok IS NOT TRUE THEN
        RAISE EXCEPTION 'FAIL: %', label;
    END IF;
    RAISE NOTICE 'PASS: %', label;
END $$;

INSERT INTO tenants (id, name) VALUES ('00000000-0000-0000-0000-0000000019a1', 'lifetime');
INSERT INTO users (id, tenant_id, email) VALUES
    ('00000000-0000-0000-0000-0000000019b1', '00000000-0000-0000-0000-0000000019a1', 'r@lifetime.test'),
    ('00000000-0000-0000-0000-0000000019b2', '00000000-0000-0000-0000-0000000019a1', 'd@lifetime.test');
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, status) VALUES
    ('00000000-0000-0000-0000-0000000019c1', '00000000-0000-0000-0000-0000000019a1',
     '00000000-0000-0000-0000-0000000019b1', 'o', 'p', 'running');
INSERT INTO plans (id, run_id, version, steps, planner_model) VALUES
    ('00000000-0000-0000-0000-0000000019d1', '00000000-0000-0000-0000-0000000019c1', 1,
     '[]'::jsonb, 'server');
INSERT INTO steps (id, run_id, plan_id, step_key, tool_name, tool_version, args_template) VALUES
    ('00000000-0000-0000-0000-0000000019e1', '00000000-0000-0000-0000-0000000019c1',
     '00000000-0000-0000-0000-0000000019d1', 's1', 't', '1.0.0', '{}'::jsonb),
    ('00000000-0000-0000-0000-0000000019e2', '00000000-0000-0000-0000-0000000019c1',
     '00000000-0000-0000-0000-0000000019d1', 's2', 't', '1.0.0', '{}'::jsonb);

-- ---------------------------------------------------------------------- request order

INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, expires_at) VALUES
    ('00000000-0000-0000-0000-0000000019f1', '00000000-0000-0000-0000-0000000019e1',
     repeat('a', 64), 'r', '00000000-0000-0000-0000-0000000019b1', now() + interval '1 hour');
UPDATE approvals SET decision = 'approved', decided_at = now(),
       decided_by = '00000000-0000-0000-0000-0000000019b2'
 WHERE id = '00000000-0000-0000-0000-0000000019f1';
INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, expires_at) VALUES
    ('00000000-0000-0000-0000-0000000019f2', '00000000-0000-0000-0000-0000000019e1',
     repeat('a', 64), 'r', '00000000-0000-0000-0000-0000000019b1', now() + interval '1 hour'),
    ('00000000-0000-0000-0000-0000000019f3', '00000000-0000-0000-0000-0000000019e2',
     repeat('a', 64), 'r', '00000000-0000-0000-0000-0000000019b1', now() + interval '1 hour');

SELECT pg_temp.al_check(
    (SELECT array_agg(request_seq ORDER BY id) FROM approvals
      WHERE step_id = '00000000-0000-0000-0000-0000000019e1') = ARRAY[1, 2],
    'a step''s requests are numbered one more than its highest');
SELECT pg_temp.al_check(
    (SELECT request_seq FROM approvals WHERE id = '00000000-0000-0000-0000-0000000019f3') = 1,
    'each step is numbered on its own');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET request_seq = 7 WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    '42501', 'a request keeps its number');
SELECT pg_temp.al_expect($$
    INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at,
                           request_seq)
    VALUES ('00000000-0000-0000-0000-0000000019e2', repeat('a', 64), 'r',
            '00000000-0000-0000-0000-0000000019b1', now() + interval '1 hour', 1)$$,
    '23505', 'two requests of a step can''t share a number');

-- --------------------------------------------------------------------------- voiding

SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = now(), void_reason = 'approver_lost'
     WHERE id = '00000000-0000-0000-0000-0000000019f2'$$,
    '23514', 'an open request can''t be voided');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = now() WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    '23514', 'a void has a reason');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = now(), void_reason = 'because'
     WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    '23514', 'a void''s reason is one of the known reasons');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = now(), void_reason = 'approver_lost'
     WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    'ok', 'an approval is voided');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET void_reason = 'ambiguous_order'
     WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    '42501', 'a void''s reason never changes');
SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = NULL, void_reason = NULL
     WHERE id = '00000000-0000-0000-0000-0000000019f1'$$,
    '42501', 'a void is never cleared');
UPDATE approvals SET decision = 'rejected', decided_at = now(),
       decided_by = '00000000-0000-0000-0000-0000000019b2'
 WHERE id = '00000000-0000-0000-0000-0000000019f2';
SELECT pg_temp.al_expect($$
    UPDATE approvals SET voided_at = now(), void_reason = 'approver_lost'
     WHERE id = '00000000-0000-0000-0000-0000000019f2'$$,
    '23514', 'only an approval is voided, never a rejection');
SELECT pg_temp.al_expect($$
    INSERT INTO approvals (step_id, action_hash, approver_role, requested_by, expires_at,
                           voided_at, void_reason)
    VALUES ('00000000-0000-0000-0000-0000000019e1', repeat('a', 64), 'r',
            '00000000-0000-0000-0000-0000000019b1', now() + interval '1 hour', now(),
            'approver_lost')$$,
    '42501', 'a request is never inserted voided');

-- ------------------------------------------------------------- proof of non-dispatch

INSERT INTO executions (step_id, attempt, idempotency_key, status) VALUES
    ('00000000-0000-0000-0000-0000000019e1', 1, 'k1', 'started'),
    ('00000000-0000-0000-0000-0000000019e2', 1, 'k2', 'started');
SELECT pg_temp.al_check(
    (SELECT reached_target IS NULL AND retryable IS NULL FROM executions
      WHERE idempotency_key = 'k1'),
    'an attempt starts without an outcome');
SELECT pg_temp.al_expect($$
    UPDATE executions SET reached_target = false WHERE idempotency_key = 'k1'$$,
    '23514', 'an outcome is recorded only when the attempt closes');
SELECT pg_temp.al_expect($$
    UPDATE executions SET status = 'succeeded', finished_at = now(), retryable = true
     WHERE idempotency_key = 'k1'$$,
    '23514', 'only a failure is retryable');
SELECT pg_temp.al_expect($$
    UPDATE executions SET status = 'failed', finished_at = now(), reached_target = false,
           retryable = true WHERE idempotency_key = 'k1'$$,
    'ok', 'a failure proven unsent and retryable is recorded');
SELECT pg_temp.al_expect($$
    UPDATE executions SET reached_target = NULL WHERE idempotency_key = 'k1'$$,
    '42501', 'a closed attempt''s outcome never changes');
SELECT pg_temp.al_expect($$
    UPDATE executions SET status = 'failed', finished_at = now() WHERE idempotency_key = 'k2'$$,
    'ok', 'an attempt closed without proof leaves its outcome unknown');

-- --------------------------------------------------------- authorization generation

SELECT pg_temp.al_check(
    (SELECT authorization_generation FROM steps
      WHERE id = '00000000-0000-0000-0000-0000000019e1') = 0,
    'a step starts at generation 0');
SELECT pg_temp.al_expect($$
    UPDATE steps SET authorization_generation = 1
     WHERE id = '00000000-0000-0000-0000-0000000019e1'$$,
    'ok', 'a generation increases');
SELECT pg_temp.al_expect($$
    UPDATE steps SET authorization_generation = 0
     WHERE id = '00000000-0000-0000-0000-0000000019e1'$$,
    '42501', 'a generation never decreases');

-- ------------------------------------------------------- a registered cancel, finished

SELECT pg_temp.al_expect($$
    UPDATE runs SET cancel_requested_at = now()
     WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    '23514', 'a registered cancel names who asked');
SELECT pg_temp.al_expect($$
    UPDATE runs SET cancel_requested_at = now(), cancel_requested_by = 'u1'
     WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    'ok', 'a cancel is registered on a live run');
SELECT pg_temp.al_expect($$
    UPDATE runs SET cancel_requested_by = 'u2' WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    '42501', 'a cancel is registered once');
SELECT pg_temp.al_expect($$
    UPDATE runs SET finalized_at = now() WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    '23514', 'a live run isn''t finished');
SELECT pg_temp.al_expect($$
    UPDATE runs SET status = 'cancelled', completed_at = now(), finalized_at = now()
     WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    'ok', 'a terminal run is finished');
SELECT pg_temp.al_expect($$
    UPDATE runs SET finalized_at = now() + interval '1 second'
     WHERE id = '00000000-0000-0000-0000-0000000019c1'$$,
    '42501', 'a run is finished once');

-- ------------------------------------------------------------------------- grants

SELECT pg_temp.al_check(
    has_column_privilege('gawe_app', 'approvals', 'voided_at', 'UPDATE')
    AND has_column_privilege('gawe_app', 'approvals', 'void_reason', 'UPDATE')
    AND has_column_privilege('gawe_app', 'approvals', 'request_seq', 'SELECT')
    AND has_column_privilege('gawe_app', 'executions', 'reached_target', 'UPDATE')
    AND has_column_privilege('gawe_app', 'executions', 'retryable', 'UPDATE')
    AND has_column_privilege('gawe_app', 'steps', 'authorization_generation', 'UPDATE')
    AND has_column_privilege('gawe_app', 'runs', 'cancel_requested_at', 'UPDATE')
    AND has_column_privilege('gawe_app', 'runs', 'cancel_requested_by', 'UPDATE')
    AND has_column_privilege('gawe_app', 'runs', 'finalized_at', 'UPDATE'),
    'the application reads and writes the new columns');
SELECT pg_temp.al_check(
    NOT has_function_privilege('gawe_app', 'approvals_request_seq()', 'EXECUTE')
    AND NOT has_function_privilege('gawe_app', 'runs_cancel_and_finish_once()', 'EXECUTE'),
    'the trigger functions aren''t callable by the application');

ROLLBACK;
