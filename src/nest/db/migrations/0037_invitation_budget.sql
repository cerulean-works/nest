-- 0037: what the hourly invitation limit counts (#226, #227).
--
-- Applied migrations are immutable: never edit this file. Change the schema by
-- adding the next numbered file (see "Database migrations" in the docs).

-- Each resend of an email invitation, with who asked for it: a resend counts
-- against that User's hourly limit as a new invitation counts against its inviter's.
-- invited_by_user_id cannot change, so a resend needs a row of its own.
CREATE TABLE project_invitation_resends (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    invitation_id      bigint NOT NULL REFERENCES project_email_invitations (id) ON DELETE CASCADE,
    resent_by_user_id  uuid NOT NULL REFERENCES users (id) ON DELETE RESTRICT,
    created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX project_invitation_resends_actor
    ON project_invitation_resends (resent_by_user_id, created_at);
CREATE INDEX project_invitation_resends_invitation
    ON project_invitation_resends (invitation_id);

-- Not CONCURRENTLY: a migration runs in a transaction. The build blocks invitation
-- writes (not reads) while it runs, which is short for this table.
CREATE INDEX project_email_invitations_inviter
    ON project_email_invitations (invited_by_user_id, created_at);
