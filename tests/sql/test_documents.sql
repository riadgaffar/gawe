-- Migration 0016 (M37): a run's document reference, and the write-once document attempts.
\set ON_ERROR_STOP on
BEGIN;
CREATE FUNCTION pg_temp.doc_expect_error(stmt text, expected text, label text) RETURNS void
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
INSERT INTO tenants (id, name) VALUES
    ('00000000-0000-0000-0000-0000000000d1', 'doc-tenant'),
    ('00000000-0000-0000-0000-0000000000d9', 'other-tenant');
INSERT INTO users (id, tenant_id, email) VALUES
    ('00000000-0000-0000-0000-0000000000d2', '00000000-0000-0000-0000-0000000000d1', 'op@synthetic.test'),
    ('00000000-0000-0000-0000-0000000000da', '00000000-0000-0000-0000-0000000000d9', 'x@synthetic.test');
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, source_id, document_ref) VALUES
    ('00000000-0000-0000-0000-0000000000d3', '00000000-0000-0000-0000-0000000000d1',
     '00000000-0000-0000-0000-0000000000d2', 'o', 'contract_review', 'C-1001',
     ('{"system": "mock", "document_id": "d1", "version_id": "v1", "sha256": "'
     || repeat('a', 64) || '", "byte_size": 10, "file_type": "pdf"}')::jsonb);
DO $$ BEGIN RAISE NOTICE 'PASS: a run from a source records its document reference'; END $$;
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile) VALUES
    ('00000000-0000-0000-0000-0000000000d4', '00000000-0000-0000-0000-0000000000d1',
     '00000000-0000-0000-0000-0000000000d2', 'o', 'contract_review');
DO $$ BEGIN RAISE NOTICE 'PASS: a run without a source has no reference'; END $$;
SELECT pg_temp.doc_expect_error(
    $$UPDATE runs SET document_ref = '{"document_id": "d", "version_id": "v", "sha256": "x"}'
      WHERE id = '00000000-0000-0000-0000-0000000000d3'$$,
    '23514', 'a reference without a real hash is refused');
SELECT pg_temp.doc_expect_error(
    $$UPDATE runs SET document_ref = (SELECT document_ref FROM runs
        WHERE id = '00000000-0000-0000-0000-0000000000d3')
      WHERE id = '00000000-0000-0000-0000-0000000000d4'$$,
    '23514', 'a reference needs the source it came from');

INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, run_id, acting_user_id)
VALUES ('00000000-0000-0000-0000-0000000000d5', '00000000-0000-0000-0000-0000000000d1',
        'contract_review', 'C-1001', 'accepted', '00000000-0000-0000-0000-0000000000d3',
        '00000000-0000-0000-0000-0000000000d2');
INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, code, acting_user_id)
VALUES ('00000000-0000-0000-0000-0000000000d6', '00000000-0000-0000-0000-0000000000d1',
        'contract_review', 'C-1002', 'refused', 'document_has_images',
        '00000000-0000-0000-0000-0000000000d2');
DO $$ BEGIN RAISE NOTICE 'PASS: an accepted and a refused attempt are recorded'; END $$;
SELECT pg_temp.doc_expect_error(
    $$INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, acting_user_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000000d1', 'contract_review',
              'C-1', 'accepted', '00000000-0000-0000-0000-0000000000d2')$$,
    '23514', 'an accepted attempt names its run');
SELECT pg_temp.doc_expect_error(
    $$INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, acting_user_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000000d1', 'contract_review',
              'C-1', 'refused', '00000000-0000-0000-0000-0000000000d2')$$,
    '23514', 'a refused attempt has a code');
SELECT pg_temp.doc_expect_error(
    $$INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, code,
        acting_user_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000000d1', 'contract_review',
              'C-1', 'refused', 'Contract text here', '00000000-0000-0000-0000-0000000000d2')$$,
    '23514', 'a code is a short word, never text');
SELECT pg_temp.doc_expect_error(
    $$INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, run_id,
        acting_user_id)
      VALUES (gen_random_uuid(), '00000000-0000-0000-0000-0000000000d9', 'contract_review',
              'C-1', 'accepted', '00000000-0000-0000-0000-0000000000d3',
              '00000000-0000-0000-0000-0000000000da')$$,
    '23503', 'an attempt cannot name another tenant''s run');
SELECT pg_temp.doc_expect_error(
    $$UPDATE document_attempts SET code = 'document_encrypted'
      WHERE id = '00000000-0000-0000-0000-0000000000d6'$$,
    '42501', 'an attempt is never changed');
SELECT pg_temp.doc_expect_error(
    $$DELETE FROM document_attempts WHERE id = '00000000-0000-0000-0000-0000000000d6'$$,
    '42501', 'an attempt is never deleted');
SET LOCAL ROLE gawe_app;
INSERT INTO document_attempts (id, tenant_id, profile, source_id, outcome, code, acting_user_id)
VALUES ('00000000-0000-0000-0000-0000000000d7', '00000000-0000-0000-0000-0000000000d1',
        'contract_review', 'C-1003', 'refused', 'document_ambiguous',
        '00000000-0000-0000-0000-0000000000d2');
SELECT count(*) FROM document_attempts;
RESET ROLE;
DO $$ BEGIN RAISE NOTICE 'PASS: the app role can record and read attempts'; END $$;
SET LOCAL ROLE gawe_app;
SELECT pg_temp.doc_expect_error(
    $$DELETE FROM document_attempts WHERE id = '00000000-0000-0000-0000-0000000000d7'$$,
    '42501', 'the app role cannot delete an attempt');
RESET ROLE;
ROLLBACK;
