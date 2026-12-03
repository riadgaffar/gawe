-- M32: people and services, provider sign-ins, sign-in requests and sessions.
--
-- `users` gains a kind (person or service) and a status (invited, active, disabled). Emails become
-- unique per tenant ignoring case; a service has no email. `user_roles` carries its tenant, so a
-- role can only be attached to a user of the same tenant. Three new tables hold the link between a
-- provider's user and a GAWE user (`user_identities`), the redirect sign-ins in flight
-- (`oidc_sign_ins`) and GAWE's sessions (`sessions`). Identities and sessions refer to their user
-- by (tenant, user, kind), so they can't cross tenants or disagree about the kind.
--
-- The application role may link identities, open sign-ins and sessions, mark them used, seen or
-- revoked, and move a person from invited to active. Nothing else: no DELETE, no other status
-- change, no other column. Everything else here is the operator's (python -m gawe.admin).

-- ----------------------------------------------------------------- pre-checks

-- What would stop this migration, or break the rules it adds: emails in one tenant that differ
-- only by case, and roles attached to a user of another tenant. The migration refuses while any
-- are left; operators can call this to list them.
CREATE FUNCTION identity_integrity_problems() RETURNS SETOF text LANGUAGE sql STABLE AS $$
    SELECT format('tenant %s has %s users with the email %s, ignoring case',
                  tenant_id, count(*), lower(email))
    FROM users
    WHERE email IS NOT NULL
    GROUP BY tenant_id, lower(email)
    HAVING count(*) > 1
    UNION ALL
    SELECT format('user %s (tenant %s) has role %s from tenant %s',
                  u.id, u.tenant_id, r.id, r.tenant_id)
    FROM user_roles ur
    JOIN users u ON u.id = ur.user_id
    JOIN roles r ON r.id = ur.role_id
    WHERE u.tenant_id <> r.tenant_id
$$;

DO $$
DECLARE
    problems text;
BEGIN
    SELECT string_agg(p, '; ') INTO problems FROM identity_integrity_problems() AS p;
    IF problems IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0014 refused: %', problems
            USING HINT = 'fix these rows, then run the migration again';
    END IF;
END $$;

-- ---------------------------------------------------------------------- users

ALTER TABLE users
    ADD COLUMN kind text NOT NULL DEFAULT 'person'
        CONSTRAINT users_kind_valid CHECK (kind IN ('person', 'service')),
    ADD COLUMN status text NOT NULL DEFAULT 'active'
        CONSTRAINT users_status_valid CHECK (status IN ('invited', 'active', 'disabled')),
    ALTER COLUMN email DROP NOT NULL,
    -- A person has an email; a service has none (NULL, never '').
    ADD CONSTRAINT users_email_by_kind CHECK ((kind = 'person') = (email IS NOT NULL)),
    ADD CONSTRAINT users_email_not_blank CHECK (email IS NULL OR btrim(email) <> ''),
    -- Only people are invited; a service is registered active.
    ADD CONSTRAINT users_invited_is_person CHECK (status <> 'invited' OR kind = 'person'),
    ADD CONSTRAINT users_tenant_id_id_kind_key UNIQUE (tenant_id, id, kind);

ALTER TABLE users DROP CONSTRAINT users_tenant_id_email_key;
-- Every lookup by email uses lower(email), the same expression, so the two can't disagree. NULLs
-- are distinct here, so a tenant can have any number of services.
CREATE UNIQUE INDEX users_tenant_email_ci ON users (tenant_id, lower(email));

-- The application may only move a person from invited to active (their first sign-in). Any other
-- change of status is the operator's.
CREATE FUNCTION users_status_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF current_user = 'gawe_app' AND NEW.status IS DISTINCT FROM OLD.status
        AND NOT (OLD.status = 'invited' AND NEW.status = 'active') THEN
        RAISE EXCEPTION 'the application cannot change a user from % to %', OLD.status, NEW.status
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER users_status_guard BEFORE UPDATE OF status ON users
    FOR EACH ROW EXECUTE FUNCTION users_status_guard();

GRANT UPDATE (status) ON users TO gawe_app;

-- --------------------------------------------------------------- roles, user_roles

ALTER TABLE roles ADD CONSTRAINT roles_tenant_id_id_key UNIQUE (tenant_id, id);

ALTER TABLE user_roles ADD COLUMN tenant_id uuid;
UPDATE user_roles ur SET tenant_id = u.tenant_id FROM users u WHERE u.id = ur.user_id;
ALTER TABLE user_roles
    ALTER COLUMN tenant_id SET NOT NULL,
    DROP CONSTRAINT user_roles_user_id_fkey,
    DROP CONSTRAINT user_roles_role_id_fkey,
    ADD CONSTRAINT user_roles_user_fkey FOREIGN KEY (tenant_id, user_id)
        REFERENCES users (tenant_id, id) ON DELETE CASCADE,
    ADD CONSTRAINT user_roles_role_fkey FOREIGN KEY (tenant_id, role_id)
        REFERENCES roles (tenant_id, id) ON DELETE CASCADE;

-- ----------------------------------------------------------------- identities

-- The provider's user (issuer, subject) linked to a GAWE user. One per user. A service also
-- records the client it must present; a person never has one.
CREATE TABLE user_identities (
    issuer    text NOT NULL CHECK (char_length(issuer) BETWEEN 1 AND 2048),
    subject   text NOT NULL CHECK (char_length(subject) BETWEEN 1 AND 255),
    tenant_id uuid NOT NULL,
    user_id   uuid NOT NULL,
    kind      text NOT NULL CHECK (kind IN ('person', 'service')),
    client_id text CHECK (client_id IS NULL OR char_length(client_id) BETWEEN 1 AND 255),
    linked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (issuer, subject),
    CONSTRAINT user_identities_one_per_user UNIQUE (user_id),
    CONSTRAINT user_identities_client_by_kind CHECK ((kind = 'service') = (client_id IS NOT NULL)),
    CONSTRAINT user_identities_user_fkey FOREIGN KEY (tenant_id, user_id, kind)
        REFERENCES users (tenant_id, id, kind)
);
GRANT SELECT, INSERT ON user_identities TO gawe_app;

-- ------------------------------------------------------------------- sign-ins

-- A redirect sign-in in flight, bound to one provider, issuer, tenant, client and redirect
-- address. Used once: used_at is set by the one UPDATE that consumes it. State and nonce are kept
-- only as hashes; the PKCE verifier is kept as is because the code exchange sends it.
CREATE TABLE oidc_sign_ins (
    state_sha256  text PRIMARY KEY CHECK (state_sha256 ~ '^[0-9a-f]{64}$'),
    tenant_id     uuid NOT NULL REFERENCES tenants(id),
    provider      text NOT NULL CHECK (provider ~ '^[a-z][a-z0-9_-]{0,63}$'),
    issuer        text NOT NULL CHECK (char_length(issuer) BETWEEN 1 AND 2048),
    client_id     text NOT NULL CHECK (char_length(client_id) BETWEEN 1 AND 255),
    redirect_uri  text NOT NULL CHECK (char_length(redirect_uri) BETWEEN 1 AND 2048),
    nonce_sha256  text NOT NULL CHECK (nonce_sha256 ~ '^[0-9a-f]{64}$'),
    code_verifier text NOT NULL CHECK (code_verifier ~ '^[A-Za-z0-9._~-]{43,128}$'),
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    used_at       timestamptz,
    CHECK (expires_at > created_at),
    CHECK (used_at IS NULL OR used_at >= created_at)
);
GRANT SELECT, INSERT ON oidc_sign_ins TO gawe_app;
GRANT UPDATE (used_at) ON oidc_sign_ins TO gawe_app;

-- ------------------------------------------------------------------- sessions

-- A GAWE session: only the token's hash is stored. People only; services send provider tokens.
CREATE TABLE sessions (
    token_sha256 text PRIMARY KEY CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    tenant_id    uuid NOT NULL,
    user_id      uuid NOT NULL,
    kind         text NOT NULL DEFAULT 'person' CHECK (kind = 'person'),
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    CHECK (expires_at > created_at),
    CHECK (last_used_at >= created_at),
    CONSTRAINT sessions_user_fkey FOREIGN KEY (tenant_id, user_id, kind)
        REFERENCES users (tenant_id, id, kind)
);
CREATE INDEX sessions_open_by_user ON sessions (user_id) WHERE revoked_at IS NULL;
GRANT SELECT, INSERT ON sessions TO gawe_app;
GRANT UPDATE (last_used_at, revoked_at) ON sessions TO gawe_app;

-- Marks only move forward: a sign-in is used once, a session is revoked once, and its last use
-- never goes back. Holds for every role; the operator's pruning deletes rows instead.
CREATE FUNCTION identity_marks_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'oidc_sign_ins' THEN
        IF OLD.used_at IS NOT NULL AND NEW.used_at IS DISTINCT FROM OLD.used_at THEN
            RAISE EXCEPTION 'a sign-in is used once' USING ERRCODE = '42501';
        END IF;
    ELSE
        IF OLD.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at THEN
            RAISE EXCEPTION 'a session is revoked once' USING ERRCODE = '42501';
        END IF;
        IF NEW.last_used_at < OLD.last_used_at THEN
            RAISE EXCEPTION 'a session''s last use never goes back' USING ERRCODE = '42501';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER oidc_sign_ins_marks BEFORE UPDATE ON oidc_sign_ins
    FOR EACH ROW EXECUTE FUNCTION identity_marks_guard();
CREATE TRIGGER sessions_marks BEFORE UPDATE ON sessions
    FOR EACH ROW EXECUTE FUNCTION identity_marks_guard();
