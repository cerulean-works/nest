-- 0054: Interconnect preflight result per execution attempt.
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Every GPU call (single-process, single-node and multi-node alike) runs the
-- interconnect preflight inside the worker job before the function or ranks start
-- and writes `interconnect.json` in the attempt's artifact directory. The
-- Controller re-validates that untrusted file (`interconnect.parse_report`) and
-- stores the bounded, sanitized report for the attempt:
--
--   interconnect_report      the normalized report (JSON object, at most 512 KiB
--                            from the Controller; the column allows 2 MiB of JSONB
--                            text so formatting cannot reject a valid normalized
--                            report), NULL when the attempt has none: an older
--                            worker or attempt, or collection has not run yet.
--   interconnect_status      PASS, WARN, UNSUPPORTED, INCONCLUSIVE or SKIPPED.
--   interconnect_reason      one constant, API-safe phrase (or NULL).
--   interconnect_node_count  nodes checked: 1 for a single-node call, 0 when
--                            SKIPPED.
--   interconnect_recorded_at when the preflight finished (from the report).
--
-- All five columns are set together, once, and never changed afterwards. An
-- attempt's result is written best effort after the attempt reaches a final state
-- (including a fail-mode refusal and a failed run); a missing report stays NULL
-- and is never backfilled.
--
-- Additive and nullable. No existing row changes.

ALTER TABLE execution_attempts
    ADD COLUMN interconnect_report jsonb,
    ADD COLUMN interconnect_status text
        CHECK (interconnect_status IN
               ('PASS', 'WARN', 'UNSUPPORTED', 'INCONCLUSIVE', 'SKIPPED')),
    ADD COLUMN interconnect_reason text
        CHECK (interconnect_reason IS NULL OR length(interconnect_reason) BETWEEN 1 AND 1024),
    ADD COLUMN interconnect_node_count integer,
    ADD COLUMN interconnect_recorded_at timestamptz,
    ADD CONSTRAINT execution_attempts_interconnect_complete
        CHECK (
            (interconnect_report IS NULL
             AND interconnect_status IS NULL
             AND interconnect_reason IS NULL
             AND interconnect_node_count IS NULL
             AND interconnect_recorded_at IS NULL)
            OR
            (interconnect_report IS NOT NULL
             AND interconnect_status IS NOT NULL
             AND interconnect_node_count IS NOT NULL
             AND interconnect_recorded_at IS NOT NULL)
        ),
    ADD CONSTRAINT execution_attempts_interconnect_report_shape
        CHECK (
            interconnect_report IS NULL
            OR (jsonb_typeof(interconnect_report) = 'object'
                AND octet_length(interconnect_report::text) <= 2097152)
        ),
    ADD CONSTRAINT execution_attempts_interconnect_report_status
        CHECK (
            interconnect_report IS NULL
            OR interconnect_report ->> 'status' = interconnect_status
        ),
    ADD CONSTRAINT execution_attempts_interconnect_report_nodes
        CHECK (
            interconnect_report IS NULL
            OR interconnect_report ->> 'node_count' = interconnect_node_count::text
        ),
    ADD CONSTRAINT execution_attempts_interconnect_node_count
        CHECK (
            interconnect_node_count IS NULL
            OR (interconnect_status = 'SKIPPED' AND interconnect_node_count = 0)
            OR (interconnect_status <> 'SKIPPED'
                AND interconnect_node_count BETWEEN 1 AND 256)
        );

CREATE INDEX execution_attempts_platform_interconnect
    ON execution_attempts (platform_id, interconnect_recorded_at DESC, id DESC)
    WHERE interconnect_report IS NOT NULL;

CREATE FUNCTION nest_execution_attempt_interconnect() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.interconnect_report IS NOT DISTINCT FROM OLD.interconnect_report
       AND NEW.interconnect_status IS NOT DISTINCT FROM OLD.interconnect_status
       AND NEW.interconnect_reason IS NOT DISTINCT FROM OLD.interconnect_reason
       AND NEW.interconnect_node_count IS NOT DISTINCT FROM OLD.interconnect_node_count
       AND NEW.interconnect_recorded_at IS NOT DISTINCT FROM OLD.interconnect_recorded_at THEN
        RETURN NEW;
    END IF;
    IF OLD.interconnect_report IS NOT NULL THEN
        RAISE EXCEPTION
            'execution_attempts interconnect preflight result is immutable once recorded'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_interconnect_immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_attempts_interconnect BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_execution_attempt_interconnect();
