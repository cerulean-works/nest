/**
 * The listener's JSON answers, as the pages read them. Fields marked "stage 2" are additive
 * server fields this redesign adds (prompt 002); everything else predates it.
 */

/** A Project member, from `GET /api/projects/<id>/members`. */
export interface Member {
	user_id: string;
	role: string;
	display_name: string | null;
	created_at: string | null;
	/** When a platform administrator's support access ends; absent or null otherwise. */
	support_expires_at?: string | null;
	/**
	 * The UTC date (`YYYY-MM-DD`) they were last active; null if never. Sent only to the Project's
	 * Owner and Admins: absent for everyone else.
	 */
	last_active_on?: string | null;
	/**
	 * Their email address. Sent only to the Project's Owner and Admins (and a platform administrator
	 * with support access): absent, not null, for everyone else.
	 */
	email?: string | null;
}

/** A Project as `GET /api/projects/<id>` answers it, with the caller's role. */
export interface ProjectDetail {
	id: string;
	name: string;
	role: string | null;
	created_at: string | null;
	owner_user_id?: string;
}

/** A pending email invitation a manager sees. */
export interface ProjectInvitation {
	id: number;
	email: string;
	role: string;
	status: string;
	expires_at: string | null;
	delivery?: { status: string } | null;
}

/** What happened to one address of a batch invitation. */
export interface InviteOutcome {
	/** Normalized, or as typed when it isn't a valid address. */
	email: string;
	status: 'created' | 'already_invited' | 'already_member' | 'invalid' | 'rate_limited';
	/** For `created`: the link, shown once. */
	link?: string;
	emailed?: boolean;
	invitation?: ProjectInvitation;
	/** For `already_invited`. */
	invitation_id?: number;
	/** For `rate_limited`, in seconds. */
	retry_after?: number;
}

export interface InviteLink {
	id: number;
	role: string;
	use_count: number;
	max_uses: number;
	status: string;
	expires_at: string | null;
}

/** An invitation to the caller, from `GET /api/invitations`. */
export interface MyInvitation {
	id: number;
	project_name: string;
	role: string;
	invited_by_name: string | null;
	expires_at: string | null;
}

/** A membership change in a Project's activity. */
export interface ProjectEvent {
	id: number;
	occurred_at: string;
	event: string;
	target_user_id: string | null;
	actor_user_id: string | null;
	actor_operator: string | null;
	old_role: string | null;
	new_role: string | null;
	reason?: string | null;
	/** Set when the membership was a platform administrator's support access. */
	support_expires_at?: string | null;
}

/** One way to connect, from `GET /api/connect`. */
export interface ConnectProfile {
	id: string;
	label: string;
	status: string;
	summary: string;
	transport: string;
	exports: string[];
}

export interface Connect {
	auth_url: string;
	/** The `NEST_AUTH_URL` line; null where the CLI's default already names this Nest. */
	auth_export: string | null;
	install: string;
	/**
	 * What `install` pins: the release `tag`, the `revision` this Controller was built from, or
	 * `main` when the build recorded no commit. Optional: an older server always installed `@main`
	 * (or its tag) and says neither.
	 */
	install_ref?: 'tag' | 'revision' | 'main' | string;
	/** The full commit this Controller was built from, or null when unknown. */
	build_revision?: string | null;
	setup: { label: string; command: string }[];
	profiles: ConnectProfile[];
	/**
	 * Why no profile is offered, or null when one is. `operator_settings` are the settings that
	 * would publish one, each `[name, value]`, `value` null where only the operator knows it.
	 * Optional so an older server's answer still reads as "unpublished".
	 */
	missing_profile?: {
		reason: 'unpublished' | 'pilot_unavailable' | 'pilot_not_approved' | 'pilot_elsewhere' | string;
		operator_settings: [string, string | null][];
	} | null;
	eligibility: {
		evaluated: boolean;
		projects: { id: string; eligible: boolean; reasons: string[] }[];
	};
	/**
	 * Whether the compute nodes of this Controller's Platform reach the network (#435): `none`
	 * when they don't. Null or absent where the server can't say (or predates it).
	 */
	compute_network?: 'full' | 'none' | null;
}

// Administration (`/api/admin`) ---------------------------------------------------------------

export interface DirectoryUser {
	id: string;
	display_name: string | null;
	email: string | null;
	status: string;
	created_at: string | null;
	disabled_at: string | null;
	/** Set once the user is deleted: final, and nothing about them is erased. */
	deleted_at?: string | null;
	platform_roles: string[];
	/** Their latest sign-in through any identity; null if they never signed in. */
	last_sign_in_at?: string | null;
}

/** `GET /api/admin/users/<id>`: the user, with their sign-ins and live sessions. */
export interface DirectoryUserDetail extends DirectoryUser {
	identities?: { issuer: string; created_at: string | null; last_login_at: string | null }[];
	/** The latest of their sign-ins and session use: only as precise as the last refresh. */
	last_active_at?: string | null;
	/** Sessions neither revoked nor expired. No ID, token or hash. */
	active_sessions?: {
		kind: 'browser' | 'cli';
		created_at: string | null;
		last_used_at: string | null;
		expires_at: string | null;
	}[];
}

/** `GET /api/admin/email`: whether email delivery is on, and nothing secret about it. */
export interface EmailSettings {
	enabled: boolean;
	provider: string | null;
	sender: string | null;
	tls_mode: string | null;
	authenticated: boolean;
	custom_ca: boolean;
	max_attempts: number | null;
	public_url: string | null;
	limits: {
		per_admin_per_hour: number;
		per_deployment_per_hour: number;
		unsent: number;
		history_days: number;
		history_size: number;
	};
}

/** One test message's delivery state, from `/api/admin/email/tests`. */
export interface TestEmail {
	id: number;
	request_id: string;
	requested_by: { id: string; name: string | null };
	recipient_hint: string;
	status: 'pending' | 'sending' | 'sent' | 'failed';
	attempts: number;
	max_attempts: number;
	last_error: string | null;
	last_error_kind: 'transient' | 'permanent' | null;
	created_at: string;
	updated_at: string;
	next_attempt_at: string;
	sent_at: string | null;
	replayed?: boolean;
}

/** Why deleting a user is refused now, from `GET /api/admin/users/<id>/deletion-impact`. */
export type DeletionBlocker =
	| 'self_deletion'
	| 'already_deleted'
	| 'project_owner'
	| 'last_project_admin'
	| 'last_org_admin'
	| 'last_platform_admin';

/** What deleting a user would affect. Counts only: no session, token or credential. */
export interface DeletionImpact {
	user: DirectoryUser;
	owned_projects: { id: string; name: string }[];
	/** Projects they administer where no other active Owner or Admin would remain. */
	sole_admin_projects: { id: string; name: string }[];
	sole_org_admin: string[];
	sole_org_admin_organizations: { id: string; name: string }[];
	project_memberships: number;
	organization_memberships: number;
	active_executions: number;
	active_sessions: number;
	/** Pending email invitations they sent plus live invite links: deletion revokes them. */
	pending_invitations: number;
	hpc_bindings: number;
	blockers: DeletionBlocker[];
}

/** What a Project still needs before it can run work on this Controller (stage 2). */
export type Requirement = 'provider' | 'platform' | 'account';

export interface Readiness {
	/** False where this server can't tell (no Provider policy reported). */
	evaluated: boolean;
	/** Empty when it can run here. */
	missing: Requirement[];
}

export interface Person {
	id: string;
	display_name: string | null;
	email: string | null;
}

export interface AdminProject {
	id: string;
	name: string;
	organization_id: string | null;
	owner_user_id: string;
	created_by_user_id: string;
	created_at: string | null;
	deleted_at: string | null;
	/** Stage 2. */
	owner?: Person | null;
	member_count?: number;
	readiness?: Readiness;
}

export interface Platform {
	id: string;
	slug: string;
	display_name: string;
	operator_name: string | null;
	scheduler: string;
	source: string;
	status: string;
	is_default: boolean;
	/**
	 * `none` for a CPU-only Platform, which has no GPUs (#460); `available` otherwise. Absent
	 * from a server that predates it.
	 */
	gpu?: 'available' | 'none';
}

export interface SlurmAccount {
	id: number;
	platform_id: string;
	account_name: string;
	kind: string;
	status: string;
	is_mode_a_default: boolean;
}

export interface AccountLink {
	project_id: string;
	platform_id: string;
	account: SlurmAccount;
	modes: string[];
	is_default: boolean;
}

export interface ProviderApproval {
	provider: string;
	project_id: string;
	status: string;
	created_at: string | null;
	updated_at: string | null;
}

export interface ProviderPolicy {
	source: 'database' | 'environment' | 'unknown';
	provider: string | null;
	approvals_effective: boolean;
}

/** A member as the admin access page lists them (stage 2). */
export interface AdminMember {
	user_id: string;
	display_name: string | null;
	email: string | null;
	role: string;
	created_at: string | null;
	support_expires_at?: string | null;
}

export interface ProjectAccess {
	project: AdminProject;
	platforms: Platform[];
	accounts: AccountLink[];
	provider_approvals: ProviderApproval[];
	policy: ProviderPolicy;
	/** Stage 2. */
	members?: AdminMember[];
	readiness?: Readiness;
}

/** A user's membership, from `GET /api/admin/users/<id>/projects` (stage 2). */
export interface Membership {
	project: AdminProject;
	role: string;
	created_at: string | null;
}

/**
 * One platform audit log entry about a User's service role, from
 * `GET /api/admin/users/<id>/role-events`: a change through the Console names the
 * administrator (`actor_user_id`), one by the operator CLI names the operator.
 */
export interface RoleEvent {
	id: number;
	occurred_at: string;
	event: 'platform_role_granted' | 'platform_role_revoked' | string;
	role: string | null;
	target_user_id: string | null;
	actor_user_id: string | null;
	actor_operator: string | null;
	database_role: string;
	reason: string | null;
}

/** A usage limit a Project or a Platform ceiling may set (F02c). */
export type LimitName =
	| 'cpu_per_request'
	| 'gpu_per_request'
	| 'nodes_per_request'
	| 'walltime_seconds'
	| 'cpu_per_project'
	| 'gpu_per_project'
	| 'active_per_project';

/** A Project's own value of one limit; `platform_id` null applies on every Platform. */
export interface ProjectLimit {
	platform_id: string | null;
	limit: LimitName;
	value: number;
	version: number;
	/** Set by a platform administrator's override: the Project's admins cannot change it. */
	locked: boolean;
	/** The name only for a current member: a platform administrator's override shows none. */
	updated_by: { id: string; display_name: string | null } | null;
	updated_at: string | null;
}

/** A platform administrator's ceiling of one limit on one Platform. */
export interface LimitCeiling {
	platform_id: string;
	limit: LimitName;
	value: number;
	version: number;
	updated_at: string | null;
}

/** What a Project's live attempts hold now. */
export interface LimitUsage {
	active: number;
	cpu: number;
	gpu: number;
}

/** `GET /api/projects/<id>/limits`, and `/api/admin/projects/<id>/limits`. */
export interface ProjectLimits {
	project_id: string;
	role: string | null;
	can_edit: boolean;
	limit_names: LimitName[];
	max_values: Record<LimitName, number>;
	admission_policy: 'nest' | 'slurm';
	platforms: { id: string; slug: string; display_name: string; granted: boolean }[];
	limits: ProjectLimit[];
	ceilings: LimitCeiling[];
	/** The deployment's own cap, null where it sets none (or leaves it to Slurm). */
	deployment: Record<LimitName, number | null>;
	usage: { total: LimitUsage; platforms: Record<string, LimitUsage> };
}

/** `GET /api/admin/limits`. */
export interface AdminLimits {
	limit_names: LimitName[];
	max_values: Record<LimitName, number>;
	admission_policy: 'nest' | 'slurm';
	platforms: Platform[];
	ceilings: LimitCeiling[];
	deployment: Record<LimitName, number | null>;
	projects: { id: string; name: string; limits: number; updated_at: string | null }[];
}

export interface AuditEvent {
	id: number;
	occurred_at: string;
	event: string;
	outcome: string;
	interface: string;
	actor_user_id: string | null;
	actor_operator: string | null;
	project_id: string | null;
	target_user_id: string | null;
	resource_type: string | null;
	resource_id: string | null;
	reason: string | null;
	note: string | null;
}

/** One field of a runtime settings section, from `GET /api/admin/settings`. */
export interface RuntimeSettingField {
	key: string;
	env: string;
	/** `database`, `default`, `file`, `env` or `env (overrides file)`. */
	source: string;
	/** What this replica has in force; `null` for a built-in default. */
	value: string | number | boolean | null;
	/** The stored version's value; `null` when unset, invalid or nothing is stored. */
	stored: string | number | boolean | null;
	safety: boolean;
	/** This replica's env or file value differs from the stored one (it is ignored). */
	drifted: boolean;
}

export interface RuntimeSettingSection {
	scope: 'deployment' | 'platform';
	section: string;
	title: string;
	schema_version: number;
	/** `database` once a version is stored, else `bootstrap` (env and `nest.toml`). */
	owner: 'database' | 'bootstrap';
	/** Whether this Controller applies the stored version (else env and `nest.toml` stay in force). */
	applied: boolean;
	stored: {
		version: number;
		schema_version: number;
		actor: string;
		reason: string | null;
		created_at: string | null;
	} | null;
	valid: boolean;
	problems: string[];
	fields: RuntimeSettingField[];
}

export interface ReplicaReport {
	section: string;
	document_version: number | null;
	schema_version: number | null;
	bootstrap_digest: string;
	drifted_fields: string[];
	reported_at: string | null;
}

export interface Replica {
	replica_id: string;
	this: boolean;
	started_at: string | null;
	heartbeat_at: string | null;
	lease_expires_at: string | null;
	live: boolean;
	nest_version: string | null;
	reports: ReplicaReport[];
}

/** `GET /api/admin/settings`: read-only. */
export interface RuntimeSettings {
	database: boolean;
	configuration_file?: string;
	loaded_at?: string | null;
	stale?: boolean;
	unsupported_sections?: string[];
	replica_id?: string;
	sections: RuntimeSettingSection[];
	replicas_error?: string | null;
	replicas: Replica[];
}

/** A Platform's latest disk check: only its level, percentage and time are kept. */
export interface PlatformDiskCheck {
	level: string;
	/** `null` when the level is `unknown` (the login node didn't answer). */
	used_percent: number | null;
	checked_at: string;
}

/** `GET /api/admin/platforms/{ref}/storage`: run storage health, counts only. */
export interface PlatformStorage {
	archive: {
		pending: number;
		archived: number;
		failed: number;
		refused: number;
	};
	sweep: {
		swept: number;
		refused: number;
	};
	input_deletion: {
		deleted: number;
		missing: number;
		refused: number;
	};
	disk: PlatformDiskCheck | null;
}

/** One recent interconnect preflight result, newest first from the API. */
export interface InterconnectResult {
	attempt_id: string;
	execution_id: string;
	project_id: string;
	project_name: string;
	attempt: number;
	/** `PASS`, `WARN`, `UNSUPPORTED`, `INCONCLUSIVE` or `SKIPPED`. */
	status: string;
	/** Closed reason code, or null when the result has no recorded reason. */
	reason_code: string | null;
	node_count: number;
	recorded_at: string;
}
