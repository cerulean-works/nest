-- 0030: Record what each execution attempt ran: its function, Python and runtime (#252).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- Three facts the Console's execution detail page and GetExecution show:
--
-- * python_version: the major.minor of the Python that pickled the call
--   (ExecuteRequest.python_version), such as "3.14".
-- * function_name: "<module>:<qualified name>" of the called function, as the
--   SDK reports it (ExecuteRequest.function_name), such as
--   "train:main.<locals>.step". Client-supplied and shown for information only:
--   it never authorizes anything, and the payload is never unpickled to find it.
--
--   Both are written with the attempt and never change. Neither is part of
--   executions.requested_options, so the request digest, and with it what an
--   idempotency key matches, is unchanged.
--
-- * runtime_digest: 0014 created it immutable from insert, and nothing ever
--   wrote it. It now holds the "sha256:<hex>" digest of the worker runtime image
--   (the Platform's SIF) the Controller observed while staging the attempt, so
--   it is recorded once, while the attempt is still `submitting`, and never
--   changes after that, like 0021's worker_protocol.
--
-- Additive: no row changes. Attempts recorded earlier keep NULL in all three,
-- which the Console shows as "not recorded".

ALTER TABLE execution_attempts
    ADD COLUMN python_version text CHECK (python_version ~ '^[0-9]{1,3}\.[0-9]{1,3}$'),
    ADD COLUMN function_name text CHECK (
        length(function_name) <= 400
        AND function_name ~ '^[^:[:space:][:cntrl:]]+:[^:[:space:][:cntrl:]]+$'
    );

CREATE TRIGGER execution_attempts_call_identity_immutable BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change('python_version', 'function_name');

-- 0014's identity trigger, without runtime_digest.
DROP TRIGGER execution_attempts_identity_immutable ON execution_attempts;
CREATE TRIGGER execution_attempts_identity_immutable BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'id', 'execution_id', 'attempt_number', 'platform_id', 'login_node_id',
        'login_node_host', 'login_node_port', 'transport_mode', 'host_key_pin_ref',
        'hpc_binding_id',
        'hpc_binding_version', 'unix_user', 'unix_uid', 'slurm_account_id', 'slurm_account',
        'slurm_account_origin', 'source_digest',
        'environment_digest', 'created_at');

CREATE FUNCTION nest_execution_attempt_runtime_digest() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.runtime_digest IS NOT DISTINCT FROM OLD.runtime_digest THEN
        RETURN NEW;
    END IF;
    IF OLD.runtime_digest IS NOT NULL THEN
        RAISE EXCEPTION 'execution_attempts.runtime_digest is immutable once recorded'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_runtime_digest_immutable';
    END IF;
    IF OLD.status <> 'submitting' THEN
        RAISE EXCEPTION 'execution_attempts.runtime_digest is recorded only before submission'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_runtime_digest_before_submission';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_attempts_runtime_digest BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_execution_attempt_runtime_digest();
