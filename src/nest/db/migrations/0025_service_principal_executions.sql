-- 0025: executions owned by a service principal (D10).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A service principal (0020) with a run.submit grant on a Project and Platform
-- may now submit executions there, so an execution, its reservation and a
-- cancellation request can name a service principal instead of a User. Exactly
-- one of the two owns each execution, and neither ever changes. A principal is
-- never a User: it gets no membership, role, browser or CLI session, and no
-- user_owned (Mode B) authority.
--
-- Every row written before this migration names a User and is unchanged.

ALTER TABLE executions
    ALTER COLUMN owner_user_id DROP NOT NULL,
    ADD COLUMN owner_service_principal_id uuid
        REFERENCES service_principals (id) ON DELETE RESTRICT,
    ADD CONSTRAINT executions_one_owner
        CHECK (num_nonnulls(owner_user_id, owner_service_principal_id) = 1);

-- Idempotency keys are scoped to the owner, as for Users (0014).
CREATE UNIQUE INDEX executions_service_idempotency
    ON executions (project_id, owner_service_principal_id, idempotency_key)
    WHERE owner_service_principal_id IS NOT NULL AND idempotency_key IS NOT NULL;
CREATE INDEX executions_service_owner ON executions (owner_service_principal_id, created_at)
    WHERE owner_service_principal_id IS NOT NULL;

DROP TRIGGER executions_identity_immutable ON executions;
CREATE TRIGGER executions_identity_immutable BEFORE UPDATE ON executions
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'execution_id', 'project_id', 'owner_user_id', 'owner_service_principal_id', 'kind',
        'idempotency_key', 'request_digest', 'requested_options', 'created_at');

-- Reservations (0018) are attributed to the execution's owner, whichever it is,
-- so per-owner admission limits count a principal's Runs on their own.
ALTER TABLE execution_reservations
    ALTER COLUMN owner_user_id DROP NOT NULL,
    ADD COLUMN owner_service_principal_id uuid
        REFERENCES service_principals (id) ON DELETE RESTRICT,
    ADD CONSTRAINT execution_reservations_one_owner
        CHECK (num_nonnulls(owner_user_id, owner_service_principal_id) = 1);

CREATE INDEX execution_reservations_service_owner
    ON execution_reservations (owner_service_principal_id, created_at)
    WHERE owner_service_principal_id IS NOT NULL;

CREATE OR REPLACE FUNCTION nest_check_execution_reservation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM execution_attempts a JOIN executions e USING (execution_id)
        WHERE a.id = NEW.attempt_id AND e.project_id = NEW.project_id
          AND e.owner_user_id IS NOT DISTINCT FROM NEW.owner_user_id
          AND e.owner_service_principal_id IS NOT DISTINCT FROM NEW.owner_service_principal_id
          AND a.platform_id = NEW.platform_id
    ) THEN
        RAISE EXCEPTION 'a reservation must name its attempt''s Project, owner and Platform'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_reservations_attribution';
    END IF;
    RETURN NEW;
END;
$$;

-- A cancellation request (0023) names who asked: a User or a service principal.
ALTER TABLE execution_attempts
    ADD COLUMN cancel_requested_by_service_principal_id uuid
        REFERENCES service_principals (id) ON DELETE RESTRICT,
    ADD CONSTRAINT execution_attempts_cancel_requested_by_service
        CHECK (cancel_requested_by_service_principal_id IS NULL
               OR (cancel_requested_at IS NOT NULL AND cancel_requested_by IS NULL));

CREATE TRIGGER execution_attempts_cancel_requester_final BEFORE UPDATE ON execution_attempts
    FOR EACH ROW WHEN (OLD.cancel_requested_at IS NOT NULL)
    EXECUTE FUNCTION nest_forbid_column_change('cancel_requested_by_service_principal_id');

-- For every writer: an attempt of a service principal's execution runs only as
-- the Controller (controller_owned, Mode A, no HPC binding), and only while an
-- active grant of the active principal gives run.submit on the execution's live
-- Project and the attempt's active Platform, still granted to that Project.
CREATE FUNCTION nest_check_service_attempt() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    principal uuid;
    project uuid;
BEGIN
    SELECT owner_service_principal_id, project_id INTO principal, project
    FROM executions WHERE execution_id = NEW.execution_id;
    IF principal IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.execution_authority IS DISTINCT FROM 'controller_owned'
       OR NEW.hpc_binding_id IS NOT NULL THEN
        RAISE EXCEPTION 'a service principal''s execution runs only as controller_owned'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_service_authority';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM service_principal_grants g
        JOIN service_principals sp ON sp.id = g.service_principal_id AND sp.status = 'active'
        JOIN projects p ON p.id = g.project_id AND p.deleted_at IS NULL
        JOIN hpc_platforms hp ON hp.id = g.platform_id AND hp.status = 'active'
        JOIN hpc_platform_project_grants pg
            ON pg.platform_id = g.platform_id AND pg.project_id = g.project_id
        WHERE g.service_principal_id = principal AND g.project_id = project
          AND g.platform_id = NEW.platform_id AND g.status = 'active'
          AND 'run.submit' = ANY (g.capabilities)
    ) THEN
        RAISE EXCEPTION 'a service principal''s attempt needs a run.submit grant in force'
            USING ERRCODE = 'check_violation',
                  CONSTRAINT = 'execution_attempts_service_grant';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER execution_attempts_service BEFORE INSERT ON execution_attempts
    FOR EACH ROW EXECUTE FUNCTION nest_check_service_attempt();
