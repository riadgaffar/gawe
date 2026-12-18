-- 0019: how long authority lasts in a run (M39). The schema half of M39's design: a durable
-- approval order (D3), approval voiding (D3), proof of non-dispatch on attempts (D2), the
-- authorization generation (D5), and a registered cancel and a "finished" mark on runs (D7).
-- Nothing in the engine uses these columns yet; every default keeps today's behaviour.
--
-- `runs.finalized_at` for runs already terminal is backfilled by the Alembic wrapper, after this
-- script: it has to compare closure events with the audit chain's payload hashes, which are
-- canonical JSON computed in Python.

-- One transaction under psql: the order is computed in a temporary table dropped at commit.
BEGIN;

-- ------------------------------------------------------------------- approval order (D3)

ALTER TABLE approvals ADD COLUMN request_seq integer CHECK (request_seq >= 1);
ALTER TABLE approvals ADD COLUMN voided_at timestamptz;
ALTER TABLE approvals ADD COLUMN void_reason text
    CHECK (void_reason IN ('approver_lost', 'ambiguous_order'));
ALTER TABLE approvals ADD CONSTRAINT approvals_void_complete
    CHECK ((voided_at IS NULL) = (void_reason IS NULL));
-- Only an approval can be voided. A decision never changes, so this holds for good.
ALTER TABLE approvals ADD CONSTRAINT approvals_void_only_approved
    CHECK (voided_at IS NULL OR decision IS NOT DISTINCT FROM 'approved');

-- Existing requests are numbered per step by `requested_at`. Approval ids are random, so within
-- a tie on the same step and time the id order means nothing. A tie is **ambiguous** when it
-- could still authorize a send: the step isn't finished and the tied requests are for its
-- current action hash. That includes a claimed step, whose write intent may be re-admitted if
-- it is proven never sent (D2). Voiding never stops a read-back, which needs no approval.
-- Within an ambiguous tie the order is by decision, least to most conclusive: approved,
-- pending, rejected. Requests for an older hash at the same time come before it. Ties on a
-- finished step are ordered by id and left alone; they authorize nothing.
CREATE TEMPORARY TABLE m39_order ON COMMIT DROP AS
WITH marked AS (
    SELECT a.id, a.step_id, a.requested_at, a.decision, a.closed_by_system,
           (s.status NOT IN ('succeeded', 'failed', 'denied', 'rejected', 'verification_blocked',
                             'verification_unknown', 'done_by_person', 'not_done_by_person')
            AND a.action_hash = s.action_hash) AS current
      FROM approvals a JOIN steps s ON s.id = a.step_id
), grouped AS (
    SELECT m.*,
           current AND count(*) FILTER (WHERE current)
               OVER (PARTITION BY step_id, requested_at) > 1 AS ambiguous
      FROM marked m
)
SELECT id, step_id, ambiguous, decision,
       row_number() OVER (
           PARTITION BY step_id
           ORDER BY requested_at,
                    current,
                    CASE WHEN NOT ambiguous THEN 0
                         WHEN decision = 'approved' THEN 0
                         WHEN decision IS NULL THEN 1
                         ELSE 2 END,
                    id) AS seq,
       bool_or(ambiguous AND decision = 'rejected')
           OVER (PARTITION BY step_id, requested_at) AS tie_rejected
  FROM grouped;

UPDATE approvals a SET request_seq = o.seq FROM m39_order o WHERE o.id = a.id;

-- Every approved request in an ambiguous tie is voided: a tie never authorizes a send.
UPDATE approvals a SET voided_at = now(), void_reason = 'ambiguous_order'
  FROM m39_order o
 WHERE o.id = a.id AND o.ambiguous AND a.decision = 'approved';

-- A pending request tied with a rejection is closed by the system, so the rejection stands as
-- the latest and nobody can approve the pending one. Its `approval.closed` event is recorded
-- when the run is finished (close_for_run's replay), like any system closure without one.
UPDATE approvals a SET decision = 'rejected', closed_by_system = true,
                       comment = 'ambiguous_order', decided_at = now()
  FROM m39_order o
 WHERE o.id = a.id AND o.ambiguous AND o.tie_rejected AND a.decision IS NULL;

ALTER TABLE approvals ALTER COLUMN request_seq SET NOT NULL;
CREATE UNIQUE INDEX approvals_request_order ON approvals (step_id, request_seq);

-- A new request is one more than the step's highest. Two inserts racing for a number collide on
-- the index; the store retries. The number never changes afterwards.
CREATE FUNCTION approvals_request_seq() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.request_seq IS NULL THEN
            NEW.request_seq := COALESCE(
                (SELECT max(request_seq) FROM approvals WHERE step_id = NEW.step_id), 0) + 1;
        END IF;
        IF NEW.voided_at IS NOT NULL OR NEW.void_reason IS NOT NULL THEN
            RAISE EXCEPTION 'an approval is voided after it is decided' USING ERRCODE = '42501';
        END IF;
    ELSE
        IF NEW.request_seq IS DISTINCT FROM OLD.request_seq THEN
            RAISE EXCEPTION 'an approval keeps its request order' USING ERRCODE = '42501';
        END IF;
        IF OLD.voided_at IS NOT NULL AND (NEW.voided_at IS DISTINCT FROM OLD.voided_at
                                          OR NEW.void_reason IS DISTINCT FROM OLD.void_reason) THEN
            RAISE EXCEPTION 'an approval is voided once' USING ERRCODE = '42501';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approvals_request_seq BEFORE INSERT OR UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION approvals_request_seq();

-- ------------------------------------------------------------- proof of non-dispatch (D2)

-- `reached_target`: false only where GAWE proved the target was never reached; null means it
-- may have been, including every attempt closed before M39. `retryable`: true only for a
-- transient failure within the retry budget. Both are written when an attempt closes, once.
ALTER TABLE executions ADD COLUMN reached_target boolean;
ALTER TABLE executions ADD COLUMN retryable boolean;
ALTER TABLE executions ADD CONSTRAINT executions_outcome_on_close CHECK (
    status <> 'started' OR (reached_target IS NULL AND retryable IS NULL));
ALTER TABLE executions ADD CONSTRAINT executions_retry_only_failures CHECK (
    retryable IS NOT TRUE OR status = 'failed');

CREATE FUNCTION executions_outcome_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'started' AND (NEW.reached_target IS DISTINCT FROM OLD.reached_target
                                    OR NEW.retryable IS DISTINCT FROM OLD.retryable) THEN
        RAISE EXCEPTION 'an attempt''s outcome is recorded once' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER executions_outcome_once BEFORE UPDATE ON executions
    FOR EACH ROW EXECUTE FUNCTION executions_outcome_once();

-- --------------------------------------------------------- authorization generation (D5)

ALTER TABLE steps ADD COLUMN authorization_generation integer NOT NULL DEFAULT 0
    CHECK (authorization_generation >= 0);

CREATE FUNCTION steps_generation_forward() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.authorization_generation < OLD.authorization_generation THEN
        RAISE EXCEPTION 'a step''s authorization generation only increases'
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER steps_generation_forward BEFORE UPDATE ON steps
    FOR EACH ROW EXECUTE FUNCTION steps_generation_forward();

-- ------------------------------------------------------- a registered cancel, finished (D7)

ALTER TABLE runs ADD COLUMN cancel_requested_at timestamptz;
ALTER TABLE runs ADD COLUMN cancel_requested_by text
    CHECK (cancel_requested_by IS NULL OR length(cancel_requested_by) BETWEEN 1 AND 128);
ALTER TABLE runs ADD COLUMN finalized_at timestamptz;
ALTER TABLE runs ADD CONSTRAINT runs_cancel_complete
    CHECK ((cancel_requested_at IS NULL) = (cancel_requested_by IS NULL));
ALTER TABLE runs ADD CONSTRAINT runs_finalized_when_terminal CHECK (
    finalized_at IS NULL
    OR status IN ('completed', 'failed', 'cancelled', 'denied', 'unknown'));

-- A cancel is registered once, and a run is finished once.
CREATE FUNCTION runs_cancel_and_finish_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.cancel_requested_at IS NOT NULL
       AND (NEW.cancel_requested_at IS DISTINCT FROM OLD.cancel_requested_at
            OR NEW.cancel_requested_by IS DISTINCT FROM OLD.cancel_requested_by) THEN
        RAISE EXCEPTION 'a cancel is registered once' USING ERRCODE = '42501';
    END IF;
    IF OLD.finalized_at IS NOT NULL AND NEW.finalized_at IS DISTINCT FROM OLD.finalized_at THEN
        RAISE EXCEPTION 'a run is finished once' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER runs_cancel_and_finish_once BEFORE UPDATE ON runs
    FOR EACH ROW EXECUTE FUNCTION runs_cancel_and_finish_once();

-- `run_finish` maintenance jobs name their run and nothing else of it. maintenance_jobs has no
-- constraint on a run-scoped kind's plan fields (0006, 0007, 0017), so none changes here.

-- ------------------------------------------------------------------------- grants

-- 0004 granted INSERT and UPDATE on runs, steps, approvals and executions, and SELECT on every
-- table, so the new columns are covered. The trigger functions run as the table owner's
-- triggers and need no EXECUTE grant; they are kept from PUBLIC like 0017's functions.
REVOKE ALL ON FUNCTION approvals_request_seq() FROM PUBLIC;
REVOKE ALL ON FUNCTION executions_outcome_once() FROM PUBLIC;
REVOKE ALL ON FUNCTION steps_generation_forward() FROM PUBLIC;
REVOKE ALL ON FUNCTION runs_cancel_and_finish_once() FROM PUBLIC;

COMMIT;
