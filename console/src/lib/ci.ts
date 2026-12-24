/**
 * CI access requests (G02e): what the server answers, and how the pages say it. Every rule is
 * the server's; these only describe what it decided.
 */

import type { StateTone } from '@cerulean-works/ui';
import { title } from './messages.ts';
import { m } from './paraglide/messages.js';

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
	/**
	 * GitHub Actions can use it now: approved, its principal, trust policy and grant all active,
	 * and CI access enabled on this Nest.
	 */
	effective: boolean;
	/** Why an approved request isn't effective; null otherwise. */
	inactive_reason: CIInactive | null;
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

/** Why an approved request can't be used now. */
export type CIInactive = 'principal_revoked' | 'policy_revoked' | 'grant_revoked' | 'not_enabled';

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
	service_principals: CIPrincipal[];
	/** `NEST_SERVICE_SESSION_LIMIT_MAX`: the most a Project may set. */
	session_limit_max: number;
}

/** A service principal holding an active grant on the Project. */
export interface CIPrincipal {
	id: string;
	name: string;
	description: string | null;
	/** Of the Console request that created it, if one of this Project's did. */
	repository: string | null;
	max_active_sessions: number;
	/** It also acts in another Project, so only the operator changes its limit. */
	shared: boolean;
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
	/** The workflow's environment, in order: name, value. */
	settings: [string, string][];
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
export const CAPABILITIES: Record<string, () => string> = {
	'project.read': m.ci_cap_project_read,
	'run.submit': m.ci_cap_run_submit,
	'run.read': m.ci_cap_run_read,
	'run.cancel': m.ci_cap_run_cancel
};

export const EVENTS: Record<string, () => string> = {
	push: m.ci_event_push,
	workflow_dispatch: () => m.ci_event_workflow_dispatch({ event: 'workflow_dispatch' }),
	schedule: m.ci_event_schedule,
	release: m.ci_event_release
};

/** A capability in words, or its code when it has none. */
export const capabilityLabel = (c: string) =>
	Object.hasOwn(CAPABILITIES, c) ? CAPABILITIES[c]() : c;

/** An event in words, or its name when it has none. */
export const eventLabel = (e: string) => (Object.hasOwn(EVENTS, e) ? EVENTS[e]() : e);

/** Run capabilities need a Platform to run on; `project.read` doesn't. */
export const needsPlatform = (capabilities: readonly string[]) =>
	capabilities.some((c) => c.startsWith('run.'));

export const MISSING: Record<CIMissing, () => string> = {
	workload_exchange: () => m.ci_missing_workload_exchange({ env: 'NEST_WORKLOAD_OIDC_AUDIENCE' }),
	service_execution: () => m.ci_missing_service_execution({ env: 'NEST_SERVICE_EXECUTION' })
};

/** What is off, as "A and B". */
export const missingText = (missing: readonly CIMissing[]): string => {
	const words = missing.map((x) => (Object.hasOwn(MISSING, x) ? MISSING[x]() : x));
	return words.length ? words.reduce((first, second) => m.ci_and({ first, second })) : '';
};

/** Why an approved request isn't working, for its page. */
export const INACTIVE: Record<CIInactive, () => string> = {
	principal_revoked: m.ci_inactive_principal_revoked,
	policy_revoked: m.ci_inactive_policy_revoked,
	grant_revoked: m.ci_inactive_grant_revoked,
	not_enabled: m.ci_inactive_not_enabled
};

/** Why an approved request isn't working, in words; a reason this Console doesn't know, as the server names it. */
export const inactiveText = (reason: string): string =>
	Object.hasOwn(INACTIVE, reason) ? INACTIVE[reason as CIInactive]() : reason;

/**
 * A request GitHub would never sign: `schedule` runs only on the default branch and `release`
 * only on a tag, so pinning either to the other kind of ref makes its token never match. A
 * hint while filling in the form; the server accepts what `nest-db service-principal` accepts.
 */
export function eventRefWarning(events: readonly string[], ref: string): string | null {
	const tag = ref.startsWith('refs/tags/');
	if (tag && events.includes('schedule')) return m.ci_warn_schedule_tag();
	if (!tag && ref.startsWith('refs/heads/') && events.includes('release'))
		return m.ci_warn_release_branch();
	return null;
}

/** "Waiting for approval", "Active", ...; an approved request that can't be used says so. */
export function statusOf(r: Pick<CIRequest, 'status' | 'effective'>): {
	tone: StateTone;
	text: string;
} {
	switch (r.status) {
		case 'pending':
			return { tone: 'running', text: m.ci_status_pending() };
		case 'approved':
			return r.effective
				? { tone: 'finished', text: m.ci_status_active() }
				: { tone: 'preempting', text: m.ci_status_approved_inactive() };
		case 'rejected':
			return { tone: 'failed', text: m.ci_status_rejected() };
		case 'revoked':
			return { tone: 'failed', text: m.ci_status_revoked() };
		case 'withdrawn':
			return { tone: 'idle', text: m.ci_status_withdrawn() };
		case 'expired':
			return { tone: 'idle', text: m.ci_status_expired() };
	}
}

/** The word for a decision, as its page labels it: "Approved", "Rejected", ... */
export function decisionLabel(status: string): string {
	const words: Record<string, () => string> = {
		approved: m.ci_decided_approved,
		rejected: m.ci_status_rejected,
		withdrawn: m.ci_status_withdrawn,
		expired: m.ci_status_expired,
		revoked: m.ci_status_revoked
	};
	return Object.hasOwn(words, status) ? words[status]() : title(status);
}

/** An Execution's kind in words, as the Execution Registry names it. */
export function executionKind(kind: string): string {
	if (kind === 'execution') return m.ci_exec_kind_execution();
	if (kind === 'batch') return m.ci_exec_kind_batch();
	return title(kind);
}

/** An Execution's status in words, as the Execution Registry names it. */
export function executionStatus(status: string): string {
	const words: Record<string, () => string> = {
		pending: m.ci_exec_pending,
		active: m.ci_exec_active,
		succeeded: m.state_succeeded,
		failed: m.state_failed,
		cancelled: m.state_cancelled
	};
	return Object.hasOwn(words, status) ? words[status]() : title(status);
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
