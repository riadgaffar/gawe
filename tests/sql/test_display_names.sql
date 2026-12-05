-- Migration 0015 (M36): the shape of a stored display name, and what the application role may
-- change on a user.
\set ON_ERROR_STOP on
BEGIN;
CREATE FUNCTION pg_temp.dn_expect_error(stmt text, expected text, label text) RETURNS void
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
CREATE FUNCTION pg_temp.dn_expect_ok(stmt text, label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE stmt;
    RAISE NOTICE 'PASS: %', label;
EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'FAIL: % (unexpected error %: %)', label, SQLSTATE, SQLERRM;
END $$;
-- Runs one statement as gawe_app: 'ok' or the expected SQLSTATE.
CREATE FUNCTION pg_temp.dn_as_app(stmt text, expected text, label text) RETURNS void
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

INSERT INTO tenants (id, name) VALUES ('00000000-0000-0000-0000-0000000002a1', 'names-tenant');
INSERT INTO users (id, tenant_id, email, display_name) VALUES
    ('00000000-0000-0000-0000-0000000002b1', '00000000-0000-0000-0000-0000000002a1',
     'ann@names.test', 'Ann Example');

-- The shape, for any writer.
SELECT pg_temp.dn_expect_ok(
    $$INSERT INTO users (tenant_id, email, display_name)
      VALUES ('00000000-0000-0000-0000-0000000002a1', 'none@names.test', NULL)$$,
    'a user may have no name');
SELECT pg_temp.dn_expect_ok(
    format($f$INSERT INTO users (tenant_id, email, display_name)
              VALUES ('00000000-0000-0000-0000-0000000002a1', 'long@names.test', %L)$f$,
           repeat('a', 100)),
    'a name of 100 characters is accepted');
SELECT pg_temp.dn_expect_error(
    format($f$INSERT INTO users (tenant_id, email, display_name)
              VALUES ('00000000-0000-0000-0000-0000000002a1', 'longer@names.test', %L)$f$,
           repeat('a', 101)),
    '23514', 'a name of 101 characters is refused');
SELECT pg_temp.dn_expect_error(
    $$INSERT INTO users (tenant_id, email, display_name)
      VALUES ('00000000-0000-0000-0000-0000000002a1', 'blank@names.test', '')$$,
    '23514', 'an empty name is refused');
SELECT pg_temp.dn_expect_error(
    $$INSERT INTO users (tenant_id, email, display_name)
      VALUES ('00000000-0000-0000-0000-0000000002a1', 'pad@names.test', ' Ann')$$,
    '23514', 'an untrimmed name is refused');
SELECT pg_temp.dn_expect_error(
    $$INSERT INTO users (tenant_id, email, display_name)
      VALUES ('00000000-0000-0000-0000-0000000002a1', 'tab@names.test', E'Ann\tExample')$$,
    '23514', 'a name with a tab is refused');
SELECT pg_temp.dn_expect_error(
    $$INSERT INTO users (tenant_id, email, display_name)
      VALUES ('00000000-0000-0000-0000-0000000002a1', 'nl@names.test', E'Ann\nExample')$$,
    '23514', 'a name with a newline is refused');

-- What the application role may change.
SELECT pg_temp.dn_as_app(
    $$UPDATE users SET display_name = 'Ann Renamed'
      WHERE id = '00000000-0000-0000-0000-0000000002b1'$$,
    'ok', 'the app role can change a name');
SELECT pg_temp.dn_expect_ok(
    $$SELECT 1 WHERE (SELECT display_name FROM users
                      WHERE id = '00000000-0000-0000-0000-0000000002b1') = 'Ann Renamed'$$,
    'the change was written');
SELECT pg_temp.dn_as_app(
    $$UPDATE users SET display_name = E'Ann\nX' WHERE id = '00000000-0000-0000-0000-0000000002b1'$$,
    '23514', 'the app role is held to the same shape');
SELECT pg_temp.dn_as_app(
    $$UPDATE users SET email = 'other@names.test'
      WHERE id = '00000000-0000-0000-0000-0000000002b1'$$,
    '42501', 'the app role still cannot change an email');
SELECT pg_temp.dn_as_app(
    $$UPDATE users SET tenant_id = tenant_id WHERE id = '00000000-0000-0000-0000-0000000002b1'$$,
    '42501', 'the app role still cannot change a tenant');

-- The pre-check lists what would block the migration. Shown with the check dropped inside this
-- transaction, which is rolled back.
ALTER TABLE users DROP CONSTRAINT users_display_name_shape;
INSERT INTO users (tenant_id, email, display_name) VALUES
    ('00000000-0000-0000-0000-0000000002a1', 'p1@names.test', ''),
    ('00000000-0000-0000-0000-0000000002a1', 'p2@names.test', repeat('a', 101)),
    ('00000000-0000-0000-0000-0000000002a1', 'p3@names.test', ' Ann '),
    ('00000000-0000-0000-0000-0000000002a1', 'p4@names.test', E'Ann\tX');
SELECT pg_temp.dn_expect_ok(
    $$SELECT 1 WHERE (SELECT count(*) FROM display_name_problems()) = 4
                 AND (SELECT count(*) FROM display_name_problems() p
                      WHERE p LIKE '%empty' OR p LIKE '%longer than 100 characters'
                         OR p LIKE '%not trimmed' OR p LIKE '%holding a control character') = 4$$,
    'the pre-check names each kind of bad name');

ROLLBACK;
