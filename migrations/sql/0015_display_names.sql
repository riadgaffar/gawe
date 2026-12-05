-- M36: people shown by name.
--
-- The application may now write `users.display_name`, so a sign-in can store the name a person's
-- provider puts in the ID token. A check keeps stored names to the shape the application writes:
-- 1 to 100 characters, no leading or trailing spaces, no control characters. The application's own
-- rule (gawe.auth.names) is stricter: it also refuses format characters, line separators and
-- surrogates, and it is applied again whenever a name is read for display, so this check is a
-- floor for rows written outside GAWE, not the guarantee.

-- ----------------------------------------------------------------- pre-check

-- Names that would break the check. The migration refuses while any are left; operators can call
-- this to list them.
CREATE FUNCTION display_name_problems() RETURNS SETOF text LANGUAGE sql STABLE AS $$
    SELECT format('user %s (tenant %s) has a display name that is %s',
                  id, tenant_id,
                  CASE
                      WHEN char_length(display_name) = 0 THEN 'empty'
                      WHEN char_length(display_name) > 100 THEN 'longer than 100 characters'
                      WHEN display_name <> btrim(display_name) THEN 'not trimmed'
                      ELSE 'holding a control character'
                  END)
    FROM users
    WHERE display_name IS NOT NULL
      AND NOT (char_length(display_name) BETWEEN 1 AND 100
               AND display_name = btrim(display_name)
               AND display_name !~ '[[:cntrl:]]')
$$;

DO $$
DECLARE
    problems text;
BEGIN
    SELECT string_agg(p, '; ') INTO problems FROM display_name_problems() AS p;
    IF problems IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0015 refused: %', problems
            USING HINT = 'fix or clear these names, then run the migration again';
    END IF;
END $$;

-- ---------------------------------------------------------------------- users

ALTER TABLE users
    ADD CONSTRAINT users_display_name_shape CHECK (
        display_name IS NULL
        OR (char_length(display_name) BETWEEN 1 AND 100
            AND display_name = btrim(display_name)
            AND display_name !~ '[[:cntrl:]]')
    );

GRANT UPDATE (display_name) ON users TO gawe_app;
