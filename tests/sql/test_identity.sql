-- Migration 0014 (M32): people and services, case-insensitive emails, tenant-consistent roles,
-- identities and sessions, single-use sign-ins, and what the application role may change.
\set ON_ERROR_STOP on
BEGIN;
CREATE FUNCTION pg_temp.id_expect_error(stmt text, expected text, label text) RETURNS void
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
CREATE FUNCTION pg_temp.id_expect_ok(stmt text, label text) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE stmt;
    RAISE NOTICE 'PASS: %', label;
EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'FAIL: % (unexpected error %: %)', label, SQLSTATE, SQLERRM;
END $$;
-- Runs one statement as gawe_app: 'ok' or the expected SQLSTATE.
CREATE FUNCTION pg_temp.id_as_app(stmt text, expected text, label text) RETURNS void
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

-- Two tenants, a person and a role in each (inserted as the owner).
INSERT INTO tenants (id, name) VALUES
    ('00000000-0000-0000-0000-0000000001a1', 'identity-tenant-1'),
    ('00000000-0000-0000-0000-0000000001a2', 'identity-tenant-2');
INSERT INTO users (id, tenant_id, email) VALUES
    ('00000000-0000-0000-0000-0000000001b1', '00000000-0000-0000-0000-0000000001a1', 'Ann@Synthetic.test'),
    ('00000000-0000-0000-0000-0000000001b2', '00000000-0000-0000-0000-0000000001a2', 'ann@synthetic.test');
INSERT INTO roles (id, tenant_id, name) VALUES
    ('00000000-0000-0000-0000-0000000001c1', '00000000-0000-0000-0000-0000000001a1', 'legal_reviewer'),
    ('00000000-0000-0000-0000-0000000001c2', '00000000-0000-0000-0000-0000000001a2', 'legal_reviewer');

SELECT pg_temp.id_expect_ok(
    $$SELECT 1 FROM users WHERE id = '00000000-0000-0000-0000-0000000001b1'
        AND kind = 'person' AND status = 'active'$$,
    'a user written without kind or status is an active person');

-- Emails: unique per tenant ignoring case; a person has one, a service has none.
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email)
      VALUES ('00000000-0000-0000-0000-0000000001a1', 'ANN@synthetic.TEST')$$,
    '23505', 'an email differing only by case is refused in the same tenant');
SELECT pg_temp.id_expect_ok(
    $$SELECT 1 FROM users WHERE id = '00000000-0000-0000-0000-0000000001b2'$$,
    'the same email is allowed in another tenant');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email, kind)
      VALUES ('00000000-0000-0000-0000-0000000001a1', NULL, 'person')$$,
    '23514', 'a person needs an email');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email) VALUES ('00000000-0000-0000-0000-0000000001a1', '  ')$$,
    '23514', 'a blank email is refused');
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO users (id, tenant_id, email, kind) VALUES
        ('00000000-0000-0000-0000-0000000001d1', '00000000-0000-0000-0000-0000000001a1', NULL, 'service'),
        ('00000000-0000-0000-0000-0000000001d2', '00000000-0000-0000-0000-0000000001a1', NULL, 'service')$$,
    'two services without email fit in one tenant');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email, kind)
      VALUES ('00000000-0000-0000-0000-0000000001a1', 'bot@synthetic.test', 'service')$$,
    '23514', 'a service has no email');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email, kind, status)
      VALUES ('00000000-0000-0000-0000-0000000001a1', NULL, 'service', 'invited')$$,
    '23514', 'only people are invited');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email, kind)
      VALUES ('00000000-0000-0000-0000-0000000001a1', 'x@synthetic.test', 'robot')$$,
    '23514', 'kind is person or service');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO users (tenant_id, email, status)
      VALUES ('00000000-0000-0000-0000-0000000001a1', 'y@synthetic.test', 'pending')$$,
    '23514', 'status is invited, active or disabled');

-- Roles: only a role of the user's own tenant.
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000001a1', '00000000-0000-0000-0000-0000000001b1',
         '00000000-0000-0000-0000-0000000001c1')$$,
    'a role of the same tenant is attached');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000001a1', '00000000-0000-0000-0000-0000000001b1',
         '00000000-0000-0000-0000-0000000001c2')$$,
    '23503', 'a role from another tenant is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000001a2', '00000000-0000-0000-0000-0000000001b1',
         '00000000-0000-0000-0000-0000000001c2')$$,
    '23503', 'a user_roles row naming the wrong tenant for its user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_roles (user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000001b2', '00000000-0000-0000-0000-0000000001c2')$$,
    '23502', 'a user_roles row needs its tenant');

-- Identities: one per user and per (issuer, subject), tenant- and kind-consistent.
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'person-1', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b1', 'person')$$,
    'a person is linked');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'person-1b', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b1', 'person')$$,
    '23505', 'a second identity for one user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'person-1', '00000000-0000-0000-0000-0000000001a2',
         '00000000-0000-0000-0000-0000000001b2', 'person')$$,
    '23505', 'one (issuer, subject) links one user');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'person-2', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b2', 'person')$$,
    '23503', 'an identity naming another tenant for its user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind, client_id) VALUES
        ('https://idp.synthetic.test', 'person-2', '00000000-0000-0000-0000-0000000001a2',
         '00000000-0000-0000-0000-0000000001b2', 'service', 'cli')$$,
    '23503', 'an identity whose kind disagrees with its user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind, client_id) VALUES
        ('https://idp.synthetic.test', 'person-2', '00000000-0000-0000-0000-0000000001a2',
         '00000000-0000-0000-0000-0000000001b2', 'person', 'cli')$$,
    '23514', 'a person has no client');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'svc-1', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001d1', 'service')$$,
    '23514', 'a service needs its client');
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind, client_id) VALUES
        ('https://idp.synthetic.test', 'svc-1', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001d1', 'service', 'script-1')$$,
    'a service is registered with its client');
SELECT pg_temp.id_expect_error(
    $$UPDATE users SET kind = 'person', email = 'svc@synthetic.test'
      WHERE id = '00000000-0000-0000-0000-0000000001d1'$$,
    '23503', 'a linked user''s kind cannot change');

-- Sessions: people only, in their own tenant.
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
        (repeat('a', 64), '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b1', now() + interval '1 hour')$$,
    'a person gets a session');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, kind, expires_at) VALUES
        (repeat('b', 64), '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001d1', 'service', now() + interval '1 hour')$$,
    '23514', 'a service gets no session');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
        (repeat('b', 64), '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001d1', now() + interval '1 hour')$$,
    '23503', 'a session for a service user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
        (repeat('c', 64), '00000000-0000-0000-0000-0000000001a2',
         '00000000-0000-0000-0000-0000000001b1', now() + interval '1 hour')$$,
    '23503', 'a session naming another tenant for its user is refused');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
        ('not-a-hash', '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b1', now() + interval '1 hour')$$,
    '23514', 'a session is stored by its hash');

-- Sign-in requests.
SELECT pg_temp.id_expect_ok(
    $$INSERT INTO oidc_sign_ins (state_sha256, tenant_id, provider, issuer, client_id, redirect_uri,
                                 nonce_sha256, code_verifier, expires_at)
      VALUES (repeat('d', 64), '00000000-0000-0000-0000-0000000001a1', 'synthetic',
              'https://idp.synthetic.test', 'gawe-ui', 'https://ui.synthetic.test/auth/callback/synthetic',
              repeat('e', 64), repeat('v', 43), now() + interval '10 minutes')$$,
    'a sign-in request is stored');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO oidc_sign_ins (state_sha256, tenant_id, provider, issuer, client_id, redirect_uri,
                                 nonce_sha256, code_verifier, expires_at)
      VALUES (repeat('f', 64), '00000000-0000-0000-0000-0000000001a1', 'synthetic',
              'https://idp.synthetic.test', 'gawe-ui', 'https://ui.synthetic.test/auth/callback/synthetic',
              repeat('e', 64), 'short', now() + interval '10 minutes')$$,
    '23514', 'a PKCE verifier is 43 to 128 unreserved characters');
SELECT pg_temp.id_expect_error(
    $$INSERT INTO oidc_sign_ins (state_sha256, tenant_id, provider, issuer, client_id, redirect_uri,
                                 nonce_sha256, code_verifier, expires_at)
      VALUES (repeat('f', 64), '00000000-0000-0000-0000-0000000001a1', 'Bad Name',
              'https://idp.synthetic.test', 'gawe-ui', 'https://ui.synthetic.test/auth/callback/x',
              repeat('e', 64), repeat('v', 43), now() + interval '10 minutes')$$,
    '23514', 'a provider name is lowercase letters, digits, - and _');

-- What the application role may do.
SELECT pg_temp.id_as_app(
    $$UPDATE oidc_sign_ins SET used_at = now() WHERE state_sha256 = repeat('d', 64) AND used_at IS NULL$$,
    'ok', 'the app role consumes a sign-in request');
SELECT pg_temp.id_expect_error(
    $$UPDATE oidc_sign_ins SET used_at = now() + interval '1 second' WHERE state_sha256 = repeat('d', 64)$$,
    '42501', 'a sign-in request is used once');
SELECT pg_temp.id_as_app(
    $$UPDATE oidc_sign_ins SET expires_at = now() + interval '1 day'$$,
    '42501', 'the app role cannot extend a sign-in request');
SELECT pg_temp.id_as_app(
    $$UPDATE sessions SET last_used_at = now() WHERE token_sha256 = repeat('a', 64)$$,
    'ok', 'the app role records a session''s use');
SELECT pg_temp.id_expect_error(
    $$UPDATE sessions SET last_used_at = last_used_at - interval '1 second'
      WHERE token_sha256 = repeat('a', 64)$$,
    '42501', 'a session''s last use never goes back');
SELECT pg_temp.id_as_app(
    $$UPDATE sessions SET expires_at = now() + interval '1 day'$$,
    '42501', 'the app role cannot extend a session');
SELECT pg_temp.id_as_app(
    $$UPDATE sessions SET revoked_at = now() WHERE token_sha256 = repeat('a', 64)$$,
    'ok', 'the app role revokes a session');
SELECT pg_temp.id_expect_error(
    $$UPDATE sessions SET revoked_at = NULL WHERE token_sha256 = repeat('a', 64)$$,
    '42501', 'a revoked session stays revoked');
SELECT pg_temp.id_as_app(
    $$INSERT INTO sessions (token_sha256, tenant_id, user_id, expires_at) VALUES
        (repeat('1', 64), '00000000-0000-0000-0000-0000000001a1',
         '00000000-0000-0000-0000-0000000001b1', now() + interval '1 hour')$$,
    'ok', 'the app role opens a session');
SELECT pg_temp.id_as_app(
    $$INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) VALUES
        ('https://idp.synthetic.test', 'person-b2', '00000000-0000-0000-0000-0000000001a2',
         '00000000-0000-0000-0000-0000000001b2', 'person')$$,
    'ok', 'the app role links an identity');
SELECT pg_temp.id_as_app(
    $$UPDATE user_identities SET subject = 'other' WHERE subject = 'person-b2'$$,
    '42501', 'the app role cannot change a link');
SELECT pg_temp.id_as_app(
    $$INSERT INTO users (tenant_id, email) VALUES ('00000000-0000-0000-0000-0000000001a1', 'z@synthetic.test')$$,
    '42501', 'the app role cannot create users');
SELECT pg_temp.id_as_app(
    $$UPDATE users SET email = 'mallory@synthetic.test' WHERE id = '00000000-0000-0000-0000-0000000001b1'$$,
    '42501', 'the app role cannot change an email');
SELECT pg_temp.id_as_app(
    $$INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
        ('00000000-0000-0000-0000-0000000001a2', '00000000-0000-0000-0000-0000000001b2',
         '00000000-0000-0000-0000-0000000001c2')$$,
    '42501', 'the app role cannot grant roles');

INSERT INTO users (id, tenant_id, email, status) VALUES
    ('00000000-0000-0000-0000-0000000001b3', '00000000-0000-0000-0000-0000000001a1',
     'invitee@synthetic.test', 'invited');
SELECT pg_temp.id_as_app(
    $$UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000001b3' AND status = 'invited'$$,
    'ok', 'the app role moves an invited person to active');
SELECT pg_temp.id_as_app(
    $$UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000001b3'$$,
    '42501', 'the app role cannot disable a user');
UPDATE users SET status = 'disabled' WHERE id = '00000000-0000-0000-0000-0000000001b3';
SELECT pg_temp.id_as_app(
    $$UPDATE users SET status = 'active' WHERE id = '00000000-0000-0000-0000-0000000001b3'$$,
    '42501', 'the app role cannot re-enable a disabled user');
SELECT pg_temp.id_as_app(
    $$DELETE FROM sessions$$, '42501', 'the app role cannot delete sessions');
SELECT pg_temp.id_as_app(
    $$DELETE FROM oidc_sign_ins$$, '42501', 'the app role cannot delete sign-in requests');
SELECT pg_temp.id_as_app(
    $$DELETE FROM user_identities$$, '42501', 'the app role cannot delete links');

-- The pre-check lists what would block the migration. Shown on a copy of the old rules: the
-- constraints are dropped inside this transaction, which is rolled back.
DROP INDEX users_tenant_email_ci;
ALTER TABLE user_roles DROP CONSTRAINT user_roles_role_fkey;
INSERT INTO users (tenant_id, email) VALUES ('00000000-0000-0000-0000-0000000001a1', 'ANN@synthetic.TEST');
INSERT INTO user_roles (tenant_id, user_id, role_id) VALUES
    ('00000000-0000-0000-0000-0000000001a1', '00000000-0000-0000-0000-0000000001b1',
     '00000000-0000-0000-0000-0000000001c2');
SELECT pg_temp.id_expect_ok(
    $$SELECT 1 WHERE (SELECT count(*) FROM identity_integrity_problems()) = 2$$,
    'the pre-check finds a case-only email clash and a cross-tenant role');

ROLLBACK;
