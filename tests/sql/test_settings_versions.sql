-- Migration 0013: settings versions are never edited or deleted, move only along their states,
-- one is active at a time, and a run may record the version it reads.
\set ON_ERROR_STOP on
BEGIN;
CREATE FUNCTION pg_temp.sv_expect_error(stmt text, expected text, label text) RETURNS void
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
INSERT INTO tenants (id, name) VALUES ('00000000-0000-0000-0000-0000000000f1', 'settings-tenant');
INSERT INTO users (id, tenant_id, email) VALUES
    ('00000000-0000-0000-0000-0000000000f2', '00000000-0000-0000-0000-0000000000f1', 'dana@synthetic.test'),
    ('00000000-0000-0000-0000-0000000000f3', '00000000-0000-0000-0000-0000000000f1', 'sam@synthetic.test');
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile) VALUES
    ('00000000-0000-0000-0000-0000000000f4', '00000000-0000-0000-0000-0000000000f1',
     '00000000-0000-0000-0000-0000000000f2', 'o', 'settings');

-- Version 1, the seed, replaces nothing and needs no proposer.
INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256)
VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 1, 'active',
        '{"large_deal_threshold": 100000}', repeat('a', 64));
DO $$ BEGIN RAISE NOTICE 'PASS: a seed version is written'; END $$;
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'it_access', 1, 'active', '{}', repeat('a', 64), 1)$$,
    '23514', 'version 1 names no base');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed', '{}', repeat('b', 64), 1)$$,
    '23514', 'a later version needs a proposer');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed', '{}', repeat('b', 64), 2,
              '00000000-0000-0000-0000-0000000000f2')$$,
    '23514', 'a version replaces an earlier one');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed', '[]', repeat('b', 64), 1,
              '00000000-0000-0000-0000-0000000000f2')$$,
    '23514', 'settings are an object');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed', '{}', 'nothex', 1,
              '00000000-0000-0000-0000-0000000000f2')$$,
    '23514', 'the hash is 64 hex characters');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed', '{}', repeat('b', 64), 1,
              '00000000-0000-0000-0000-0000000000ff')$$,
    '23503', 'the proposer is a user of the tenant');
SELECT pg_temp.sv_expect_error(
    $$INSERT INTO tenant_settings_versions (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
      VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'active', '{}', repeat('b', 64), 1,
              '00000000-0000-0000-0000-0000000000f2')$$,
    '23505', 'only one version is active');

INSERT INTO tenant_settings_versions
    (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by, dry_run)
VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 2, 'proposed',
        '{"large_deal_threshold": 250000}', repeat('b', 64), 1,
        '00000000-0000-0000-0000-0000000000f2', '{"changed": 0}');
DO $$ BEGIN RAISE NOTICE 'PASS: a proposal is written'; END $$;

-- Nothing about a version but its state, its decision and (once) its run may change.
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET settings = '{"large_deal_threshold": 1}'
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'values are never edited');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET settings_sha256 = repeat('c', 64)
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'the hash is never edited');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET base_version = NULL, version = 1
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'the number and base are never edited');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET dry_run = '{"changed": 9}'
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'the saved dry run is never edited');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET decided_by = '00000000-0000-0000-0000-0000000000f3'
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'a decision comes with a state change');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET state = 'retired'
      WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'a proposal is never retired');
UPDATE tenant_settings_versions SET run_id = '00000000-0000-0000-0000-0000000000f4'
WHERE app = 'contract_review' AND version = 2;
DO $$ BEGIN RAISE NOTICE 'PASS: the applying run is recorded'; END $$;
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET run_id = NULL WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'the run is recorded once');

-- Activation: the old active version retires first, then the proposal becomes active.
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET state = 'active' WHERE app = 'contract_review' AND version = 2$$,
    '23505', 'a second active version is refused');
UPDATE tenant_settings_versions SET state = 'retired' WHERE app = 'contract_review' AND version = 1;
UPDATE tenant_settings_versions SET state = 'active', decided_by = '00000000-0000-0000-0000-0000000000f3',
    decided_at = now() WHERE app = 'contract_review' AND version = 2;
DO $$ BEGIN RAISE NOTICE 'PASS: retire then activate'; END $$;
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET state = 'active' WHERE app = 'contract_review' AND version = 1$$,
    '42501', 'a retired version stays retired');
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET state = 'proposed' WHERE app = 'contract_review' AND version = 2$$,
    '42501', 'an active version goes back to nothing but retired');

INSERT INTO tenant_settings_versions
    (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 3, 'proposed', '{}', repeat('d', 64), 2,
        '00000000-0000-0000-0000-0000000000f2');
UPDATE tenant_settings_versions SET state = 'rejected' WHERE app = 'contract_review' AND version = 3;
SELECT pg_temp.sv_expect_error(
    $$UPDATE tenant_settings_versions SET state = 'active' WHERE app = 'contract_review' AND version = 3$$,
    '42501', 'a rejected version stays rejected');

SELECT pg_temp.sv_expect_error(
    $$DELETE FROM tenant_settings_versions WHERE app = 'contract_review' AND version = 3$$,
    '42501', 'versions are never deleted');
SELECT pg_temp.sv_expect_error(
    $$TRUNCATE tenant_settings_versions CASCADE$$, '42501', 'the table is never truncated');

-- Runs record the version they read; one from before M30 has none.
DO $$ BEGIN
    IF (SELECT settings_version FROM runs WHERE id = '00000000-0000-0000-0000-0000000000f4') IS NOT NULL THEN
        RAISE EXCEPTION 'FAIL: a run made without a version reads back with one';
    END IF;
    RAISE NOTICE 'PASS: a run made without a version has none';
END $$;
SELECT pg_temp.sv_expect_error(
    $$UPDATE runs SET settings_version = 0 WHERE id = '00000000-0000-0000-0000-0000000000f4'$$,
    '23514', 'a run''s version is at least 1');

SET LOCAL ROLE gawe_app;
INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, settings_version) VALUES
    ('00000000-0000-0000-0000-0000000000f5', '00000000-0000-0000-0000-0000000000f1',
     '00000000-0000-0000-0000-0000000000f2', 'o', 'contract_review', 2);
INSERT INTO tenant_settings_versions
    (tenant_id, app, version, state, settings, settings_sha256, base_version, proposed_by)
VALUES ('00000000-0000-0000-0000-0000000000f1', 'contract_review', 4, 'proposed', '{}', repeat('e', 64), 2,
        '00000000-0000-0000-0000-0000000000f2');
UPDATE tenant_settings_versions SET state = 'superseded' WHERE app = 'contract_review' AND version = 4;
SELECT count(*) FROM tenant_settings_versions;
DO $$ BEGIN RAISE NOTICE 'PASS: the app role can write runs with a version and settle versions'; END $$;
SELECT pg_temp.sv_expect_error(
    $$DELETE FROM tenant_settings_versions WHERE version = 4$$,
    '42501', 'the app role has no delete');
RESET ROLE;
ROLLBACK;
