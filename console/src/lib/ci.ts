/**
 * CI access requests (G02e): what the server answers, and how the pages say it. Every rule is
 * the server's; these only describe what it decided.
 */

export type CIStatus = 'pending' | 'approved' | 'rejected' | 'withdrawn' | 'expired' | 'revoked';

export interface CIPerson {
	id: string;
	name: string | null;
}

/** One request, from `/api/projects/<id>/ci-access` or `/api/admin/ci-access`. */
export interface CIRequest {
	id: string;
	project_id: string;
	/** In the admin list only. */
	project_name?: string;
	platform_name?: string;
	repository: string;
	repository_id: string;
	repository_owner_id: string;
	ref: string;
	workflow: string;
	events: string[];
	capabilities: string[];
	platform_id: string | null;
	note: string | null;
	status: CIStatus;
	/** Approved, and its service principal still active: GitHub Actions can sign in with it. */
	effective: boolean;
	principal_status: string | null;
	requested_by: CIPerson | null;
	created_at: string | null;
	expires_at: string | null;
	decided_by: CIPerson | null;
	decided_at: string | null;
	decision_reason: string | null;
	service_principal_id: string | null;
	trust_policy_id: string | null;
	grant_id: number | null;
	revoked_by: CIPerson | null;
	revoked_at: string | null;
	revoke_reason: string | null;
}

/** What is off on this deployment, by name. */
export type CIMissing = 'workload_exchange' | 'service_execution';

export interface CIProjectView {
	project_id: string;
	role: string;
	enabled: boolean;
	missing: CIMissing[];
	audience: string | null;
	lookup_available: boolean;
	events: string[];
	capabilities: string[];
	platforms: { id: string; slug: string; display_name: string }[];
	request_ttl_days: number;
	gh_command: string;
	requests: CIRequest[];
}

export interface CIExchange {
	id: string;
	created_at: string | null;
	expires_at: string | null;
	revoked_at: string | null;
	revoked_reason: string | null;
	ref: string | null;
	sha: string | null;
	event_name: string | null;
	run_id: string | null;
	run_attempt: string | null;
}

export interface CIExecution {
	execution_id: string;
	kind: string;
	status: string;
	created_at: string | null;
	finished_at: string | null;
}

export interface CIWorkflow {
	gateway: 'published' | 'private' | 'hosted' | 'unpublished';
	path: string;
	settings: Record<string, string>;
	yaml: string;
}

export interface CIDetail {
	request: CIRequest;
	enabled: boolean;
	missing: CIMissing[];
	workflow: CIWorkflow | null;
	exchanges: CIExchange[];
	executions: CIExecution[];
}

export interface CIAdminList {
	enabled: boolean;
	missing: CIMissing[];
	requests: CIRequest[];
}

export interface CILookup {
	available: boolean;
	command: string;
	repository: string | null;
	repository_id: string | null;
	repository_owner_id: string | null;
}

/** What each capability lets the workflow do, for someone choosing them. */
export const CAPABILITIES: Record<string, string> = {
	'project.read': 'Read the Project',
	'run.submit': 'Submit runs',
	'run.read': 'Read runs and their logs',
	'run.cancel': 'Cancel runs'
};

export const EVENTS: Record<string, string> = {
	push: 'Push to the ref',
	workflow_dispatch: 'Run by hand (workflow_dispatch)',
	schedule: 'On a schedule',
	release: 'On a release'
};

/** Run capabilities need a Platform to run on; `project.read` doesn't. */
export const needsPlatform = (capabilities: readonly string[]) =>
	capabilities.some((c) => c.startsWith('run.'));

export const MISSING: Record<CIMissing, string> = {
	workload_exchange: 'GitHub Actions sign-in (NEST_WORKLOAD_OIDC_AUDIENCE)',
	service_execution: 'service executions (NEST_SERVICE_EXECUTION)'
};

/** "Approved", "Revoked", ...; an approved request whose principal was revoked elsewhere says so. */
export function statusOf(r: Pick<CIRequest, 'status' | 'effective'>): {
	tone: 'ok' | 'warn' | 'bad' | 'plain' | 'info';
	text: string;
} {
	switch (r.status) {
		case 'pending':
			return { tone: 'info', text: 'Waiting for approval' };
		case 'approved':
			return r.effective
				? { tone: 'ok', text: 'Active' }
				: { tone: 'warn', text: 'Approved, not active' };
		case 'rejected':
			return { tone: 'bad', text: 'Rejected' };
		case 'revoked':
			return { tone: 'bad', text: 'Revoked' };
		case 'withdrawn':
			return { tone: 'plain', text: 'Withdrawn' };
		case 'expired':
			return { tone: 'plain', text: 'Expired' };
	}
}

/**
 * The server's own patterns (`nest.db.service_principals`), for hints while typing only: the
 * server checks every value again and its answer is the one that counts.
 */
export const REPOSITORY = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
export const NUMERIC_ID = /^[0-9]{1,20}$/;
export const REF = /^refs\/(heads|tags)\/[^*?[\]\s\\]{1,200}$/;
export const WORKFLOW = /^\.github\/workflows\/[A-Za-z0-9_.-]{1,100}\.ya?ml$/;

/** The `gh api` command for a repository, from the server's template. */
export const ghCommand = (template: string, repository: string) =>
	template.replace('{repository}', REPOSITORY.test(repository) ? repository : 'OWNER/NAME');
