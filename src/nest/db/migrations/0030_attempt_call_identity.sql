-- 0030: Record what each execution attempt ran (#252).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- For the Console and GetExecution to show it, each new attempt records:
--
--   python_version   the client's Python major.minor (ExecuteRequest.python_version)
--   function_module  the called function's __module__ (ExecuteRequest.function)
--   function_name    its __qualname__
--
-- They are written with the attempt at admission and never change. They are
-- labels the caller sent: they never select what runs (the serialized call
-- does) and are not part of the request digest. The Controller never unpickles
-- a payload to find them.
--
-- runtime_digest (0014) was immutable from insert, so it could never be filled
-- in: the Controller learns the worker image's digest on the login node after
-- the attempt is recorded. It now follows worker_protocol (0021): set once, while
-- the attempt is still `submitting`, and never changed afterwards.
--
-- Additive: no row changes during the upgrade. Attempts recorded before it keep
-- NULL in all four columns and are shown as not recorded.

ALTER TABLE execution_attempts
    ADD COLUMN python_version text CHECK (python_version ~ '^[0-9]{1,3}\.[0-9]{1,3}$'),
    ADD COLUMN function_module text
        CHECK (length(function_module) BETWEEN 1 AND 256 AND function_module !~ '[[:cntrl:][:space:]]'),
    ADD COLUMN function_name text
        CHECK (length(function_name) BETWEEN 1 AND 256 AND function_name !~ '[[:cntrl:][:space:]]'),
    ADD CONSTRAINT execution_attempts_function_complete
        CHECK ((function_module IS NULL) = (function_name IS NULL));

-- The same identity columns as 0014, without runtime_digest, plus the new ones.
DROP TRIGGER execution_attempts_identity_immutable ON execution_attempts;
CREATE TRIGGER execution_attempts_identity_immutable BEFORE UPDATE ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'id', 'execution_id', 'attempt_number', 'platform_id', 'login_node_id',
        'login_node_host', 'login_node_port', 'transport_mode', 'host_key_pin_ref',
        'hpc_binding_id',
        'hpc_binding_version', 'unix_user', 'unix_uid', 'slurm_account_id', 'slurm_account',
        'slurm_account_origin', 'source_digest',
        'environment_digest', 'created_at',
        'python_version', 'function_module', 'function_name');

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
