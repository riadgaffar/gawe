-- 0018: approvals GAWE closes itself. When a run ends with an approval still open, the engine
-- rejects it as the system so nobody can approve it later (`close_for_run`). The decider column
-- is a user id, so that write failed on Postgres from the start: the run was already ended and
-- the rest of finishing it (the outcome record, `finished`) never ran.
--
-- A system closure is a rejection with no user: `closed_by_system` is true, `decided_by` is
-- null, and the reason code is the comment. It is only ever a rejection, and like every decision
-- it is final.

ALTER TABLE approvals ADD COLUMN closed_by_system boolean NOT NULL DEFAULT false;

-- Replace 0001's "decision, decider and time together" check, found by its text: it was created
-- without a name.
DO $$
DECLARE
    found text;
BEGIN
    SELECT conname INTO STRICT found FROM pg_constraint
     WHERE conrelid = 'approvals'::regclass AND contype = 'c'
       AND pg_get_constraintdef(oid) LIKE '%(decision IS NULL) = (decided_by IS NULL)%';
    EXECUTE format('ALTER TABLE approvals DROP CONSTRAINT %I', found);
END $$;

ALTER TABLE approvals ADD CONSTRAINT approvals_decision_complete CHECK (
    (decision IS NULL) = (decided_at IS NULL)
    AND (decided_by IS NOT NULL) = (decision IS NOT NULL AND NOT closed_by_system));
ALTER TABLE approvals ADD CONSTRAINT approvals_system_closes_by_rejecting CHECK (
    NOT closed_by_system OR decision IS NOT DISTINCT FROM 'rejected');

-- 0017's guard, now also keeping `closed_by_system` fixed once decided.
CREATE OR REPLACE FUNCTION approvals_decision_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.decision IS NOT NULL THEN
        IF NEW.decision IS DISTINCT FROM OLD.decision
            OR NEW.decided_by IS DISTINCT FROM OLD.decided_by
            OR NEW.decided_at IS DISTINCT FROM OLD.decided_at
            OR NEW.closed_by_system IS DISTINCT FROM OLD.closed_by_system
            OR NEW.decider_revision IS DISTINCT FROM OLD.decider_revision THEN
            RAISE EXCEPTION 'an approval is decided once' USING ERRCODE = '42501';
        END IF;
    ELSIF NEW.decision IS NOT NULL THEN
        NEW.decider_revision := (SELECT auth_revision FROM users WHERE id = NEW.decided_by);
    ELSIF NEW.decider_revision IS NOT NULL THEN
        RAISE EXCEPTION 'decider_revision is set by deciding' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
