-- 0027: CI access requests from the Console (G02e).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).
--
-- A Project's Owner or Admin may ask, in the Console, for a GitHub Actions
-- service principal for their Project. A request is only a record: while it is
-- pending it grants nothing, and no row here is ever read by authentication or
-- authorization. A platform administrator approves it, and the approval creates
-- the service principal, its trust policy and its grant (0020) in the same
-- transaction, through the same code as `nest-db service-principal create`,
-- `trust` and `grant`, naming the administrator as the operator. Those rows stay
-- the only authority. Revoking an approved request revokes its principal, which
-- revokes the policy, the grant and every live service session (0020 cascade).
--
-- The requested values carry the same checks as workload_trust_policies, so a
-- request can never hold a value a trust policy would refuse. They are immutable:
-- to change one, withdraw the request and make another. Only the status moves,
-- once, from pending to approved, rejected, withdrawn or expired, and from
-- approved to revoked; every move is recorded in the security audit log
-- (ci_access.*). Rows are never deleted. Nothing secret is stored.

CREATE TABLE ci_access_requests (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id            uuid NOT NULL REFERENCES projects (id) ON DELETE RESTRICT,
    requested_by_user_id  uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    -- What a trust policy would pin: the same checks as 0020's.
    repository            text NOT NULL
                          CHECK (repository ~ '^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$'),
    repository_id         text NOT NULL CHECK (repository_id ~ '^[0-9]{1,20}$'),
    repository_owner_id   text NOT NULL CHECK (repository_owner_id ~ '^[0-9]{1,20}$'),
    ref                   text NOT NULL CHECK (ref ~ '^refs/(heads|tags)/[^*?\[\]\s\\]{1,200}$'),
    workflow              text NOT NULL
                          CHECK (workflow ~ '^\.github/workflows/[A-Za-z0-9_.-]{1,100}\.ya?ml$'),
    event_names           text[] NOT NULL
                          CHECK (cardinality(event_names) BETWEEN 1 AND 4
                                 AND event_names <@ ARRAY['push', 'workflow_dispatch',
                                                          'schedule', 'release']::text[]),
    -- What the Console lets a Project ask for: never platform.read.
    capabilities          text[] NOT NULL
                          CHECK (cardinality(capabilities) BETWEEN 1 AND 4
                                 AND capabilities <@ ARRAY['project.read', 'run.read',
                                                           'run.submit', 'run.cancel']::text[]),
    -- The Platform of the run.* capabilities; NULL for project.read alone.
    platform_id           uuid REFERENCES hpc_platforms (id) ON DELETE RESTRICT,
    note                  text CHECK (length(note) BETWEEN 1 AND 500),
    status                text NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'approved', 'rejected', 'withdrawn',
                                            'expired', 'revoked')),
    created_at            timestamptz NOT NULL DEFAULT now(),
    -- A pending request expires unanswered: it can then never be approved.
    expires_at            timestamptz NOT NULL,
    decided_at            timestamptz,
    decided_by_user_id    uuid REFERENCES users (id) ON DELETE RESTRICT,
    decision_reason       text CHECK (length(decision_reason) BETWEEN 1 AND 1000),
    -- What the approval created (0020), for the tab and for revocation.
    service_principal_id  uuid REFERENCES service_principals (id) ON DELETE RESTRICT,
    trust_policy_id       uuid REFERENCES workload_trust_policies (id) ON DELETE RESTRICT,
    grant_id              bigint REFERENCES service_principal_grants (id) ON DELETE RESTRICT,
    revoked_at            timestamptz,
    revoked_by_user_id    uuid REFERENCES users (id) ON DELETE RESTRICT,
    revoke_reason         text CHECK (length(revoke_reason) BETWEEN 1 AND 1000),
    CHECK (expires_at > created_at),
    CHECK (platform_id IS NOT NULL
           OR NOT (capabilities && ARRAY['run.read', 'run.submit', 'run.cancel']::text[])),
    CHECK ((status = 'pending') = (decided_at IS NULL)),
    CHECK ((status IN ('approved', 'revoked'))
           = (service_principal_id IS NOT NULL AND trust_policy_id IS NOT NULL
              AND grant_id IS NOT NULL)),
    CHECK ((status = 'revoked') = (revoked_at IS NOT NULL))
);

CREATE INDEX ci_access_requests_project ON ci_access_requests (project_id, created_at);
CREATE INDEX ci_access_requests_status ON ci_access_requests (status, created_at);
CREATE UNIQUE INDEX ci_access_requests_principal ON ci_access_requests (service_principal_id)
    WHERE service_principal_id IS NOT NULL;

-- The request itself never changes; only its decision and revocation are filled in.
CREATE TRIGGER ci_access_requests_immutable BEFORE UPDATE ON ci_access_requests
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_column_change(
        'id', 'project_id', 'requested_by_user_id', 'repository', 'repository_id',
        'repository_owner_id', 'ref', 'workflow', 'event_names', 'capabilities', 'platform_id',
        'note', 'created_at', 'expires_at');
CREATE TRIGGER ci_access_requests_no_delete BEFORE DELETE ON ci_access_requests
    FOR EACH ROW EXECUTE FUNCTION nest_forbid_change();
CREATE TRIGGER ci_access_requests_no_truncate BEFORE TRUNCATE ON ci_access_requests
    FOR EACH STATEMENT EXECUTE FUNCTION nest_forbid_change();

-- Status moves once: pending to a decision, approved to revoked. Nothing else.
CREATE FUNCTION nest_check_ci_access_request() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
        (OLD.status = 'pending'
         AND NEW.status IN ('approved', 'rejected', 'withdrawn', 'expired'))
        OR (OLD.status = 'approved' AND NEW.status = 'revoked')
    ) THEN
        RAISE EXCEPTION 'a CI access request cannot move from % to %', OLD.status, NEW.status
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'ci_access_requests_status_transition';
    END IF;
    IF NEW.status IS NOT DISTINCT FROM OLD.status AND (
        NEW.decided_at IS DISTINCT FROM OLD.decided_at
        OR NEW.decided_by_user_id IS DISTINCT FROM OLD.decided_by_user_id
        OR NEW.decision_reason IS DISTINCT FROM OLD.decision_reason
        OR NEW.service_principal_id IS DISTINCT FROM OLD.service_principal_id
        OR NEW.trust_policy_id IS DISTINCT FROM OLD.trust_policy_id
        OR NEW.grant_id IS DISTINCT FROM OLD.grant_id
        OR NEW.revoked_at IS DISTINCT FROM OLD.revoked_at
        OR NEW.revoked_by_user_id IS DISTINCT FROM OLD.revoked_by_user_id
        OR NEW.revoke_reason IS DISTINCT FROM OLD.revoke_reason
    ) THEN
        RAISE EXCEPTION 'a CI access request''s decision is final'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'ci_access_requests_decision_final';
    END IF;
    IF OLD.status = 'approved' AND NEW.status = 'revoked' AND (
        NEW.decided_at IS DISTINCT FROM OLD.decided_at
        OR NEW.decided_by_user_id IS DISTINCT FROM OLD.decided_by_user_id
        OR NEW.decision_reason IS DISTINCT FROM OLD.decision_reason
        OR NEW.service_principal_id IS DISTINCT FROM OLD.service_principal_id
        OR NEW.trust_policy_id IS DISTINCT FROM OLD.trust_policy_id
        OR NEW.grant_id IS DISTINCT FROM OLD.grant_id
    ) THEN
        RAISE EXCEPTION 'revoking a CI access request keeps its approval'
            USING ERRCODE = 'integrity_constraint_violation',
                  CONSTRAINT = 'ci_access_requests_decision_final';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER ci_access_requests_check BEFORE UPDATE ON ci_access_requests
    FOR EACH ROW EXECUTE FUNCTION nest_check_ci_access_request();

-- The security audit log: who asked, who decided, why, and what it created.
-- actor_user_id and the free-text reason (note) come from the transaction's audit
-- context: the requester, the deciding administrator, or the Owner or Admin who
-- withdrew or revoked. An expiry names nobody.
CREATE FUNCTION nest_security_audit_ci_access() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NULL;
    END IF;
    PERFORM nest_security_audit(
        CASE WHEN TG_OP = 'INSERT' THEN 'ci_access.requested' ELSE 'ci_access.' || NEW.status END,
        p_project => NEW.project_id, p_resource_type => 'ci_access_request',
        p_resource_id => NEW.id::text,
        p_details => jsonb_build_object(
            'requested_by_user_id', NEW.requested_by_user_id,
            'decided_by_user_id', NEW.decided_by_user_id,
            'revoked_by_user_id', NEW.revoked_by_user_id,
            'repository_id', NEW.repository_id,
            'repository_owner_id', NEW.repository_owner_id,
            'events', array_to_string(NEW.event_names, ','),
            'capabilities', array_to_string(NEW.capabilities, ','),
            'platform_id', NEW.platform_id,
            'service_principal_id', NEW.service_principal_id,
            'trust_policy_id', NEW.trust_policy_id,
            'grant_id', NEW.grant_id));
    RETURN NULL;
END;
$$;

CREATE TRIGGER ci_access_requests_security_audit AFTER INSERT OR UPDATE ON ci_access_requests
    FOR EACH ROW EXECUTE FUNCTION nest_security_audit_ci_access();
