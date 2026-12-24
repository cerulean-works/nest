import { error } from '@sveltejs/kit';
import { invalidate } from '$app/navigation';
import { ApiError, get, post, SHELL, SignedOut, type Shell } from '#lib/api.ts';
import { change } from '#lib/change.ts';
import { describe, title } from '#lib/messages.ts';
import { m } from '#lib/paraglide/messages.js';
import type {
	AdminProject,
	AuditEvent,
	Person,
	ProjectAccess,
	Readiness,
	Requirement
} from '#lib/types.ts';

/**
 * Whether the server no longer lets the caller administer: the session ended, or they are no
 * longer a platform administrator. The shell is read again, so the sidebar drops Platform (or
 * the sign-in page shows), wherever the refusal arrives.
 */
export function revoked(failure: unknown): boolean {
	const gone =
		failure instanceof SignedOut ||
		(failure instanceof ApiError && failure.reason === 'platform_admin_required');
	// After the load that failed has settled: a load can't invalidate its own layout.
	if (gone) setTimeout(() => void invalidate(SHELL));
	return gone;
}

/** A Platform page's read, in a `load`: a refusal becomes the error page, or sign-in. */
export async function adminGet<T>(path: string, fetch: typeof globalThis.fetch): Promise<T> {
	try {
		return await get<T>(path, fetch);
	} catch (failure) {
		revoked(failure);
		const status = failure instanceof ApiError ? failure.status : 503;
		error(status === 404 ? 404 : status, describe(failure));
	}
}

/** Whether the shell counts the caller as a platform admin: Platform loads read nothing else. */
export async function isAdmin(parent: () => Promise<Record<string, unknown>>) {
	const { shell } = await parent();
	return !!(shell as Shell | null)?.admin;
}

/** A person, by name, then email. */
export const nameOf = (p: Pick<Person, 'display_name' | 'email'> | null | undefined) =>
	p?.display_name || p?.email || m.nav_unnamed_user();

const USER_STATUSES: Record<string, () => string> = {
	active: m.adminu_status_active,
	disabled: m.adminu_status_disabled,
	deleted: m.adminu_status_deleted
};

/** A user's status in words; one this Console doesn't know, as the server names it. */
export const userStatusLabel = (status: string) =>
	Object.hasOwn(USER_STATUSES, status) ? USER_STATUSES[status]() : title(status);

const ROLES: Record<string, () => string> = {
	owner: m.role_owner,
	admin: m.role_admin,
	member: m.role_member,
	viewer: m.role_viewer
};

/** A Project role in words; one this Console doesn't know, as the server names it. */
export const roleLabel = (role: string) =>
	Object.hasOwn(ROLES, role) ? ROLES[role]() : title(role);

/** What each requirement is called, short, and what it means, for someone new to Nest. */
export const REQUIREMENTS: Record<Requirement, { label: string; need: string; gloss: string }> = {
	// Getters: each read says it in the page's current language.
	provider: {
		get label() {
			return m.adminu_req_provider_label();
		},
		get need() {
			return m.adminu_req_provider_label();
		},
		get gloss() {
			return m.adminu_req_provider_gloss();
		}
	},
	platform: {
		get label() {
			return m.adminu_req_platform_label();
		},
		get need() {
			return m.adminu_req_platform_need();
		},
		get gloss() {
			return m.adminu_req_platform_gloss();
		}
	},
	account: {
		get label() {
			return m.adminu_req_account_label();
		},
		get need() {
			return m.adminu_req_account_need();
		},
		get gloss() {
			return m.adminu_req_account_gloss();
		}
	}
};

export const ORDER: Requirement[] = ['provider', 'platform', 'account'];

/**
 * What a Project still needs, from its access, where the server doesn't say (an older server):
 * the old Console's rule. An approval counts only where recorded approvals decide admission.
 */
export function readinessOf(access: ProjectAccess): Readiness {
	if (access.readiness) return access.readiness;
	const policy = access.policy;
	if (!policy || policy.source === 'unknown') return { evaluated: false, missing: [] };
	const approved =
		policy.approvals_effective &&
		policy.source === 'database' &&
		access.provider_approvals.some(
			(a) => a.status === 'approved' && a.provider === policy.provider
		);
	const missing: Requirement[] = [];
	if (!approved) missing.push('provider');
	if (!access.platforms.length) missing.push('platform');
	if (!access.accounts.some((l) => l.is_default)) missing.push('account');
	return { evaluated: true, missing };
}

/** A Project's state in a list, in words. */
export function statusOf(project: AdminProject): {
	/** A StateMark's state. */
	state: 'finished' | 'preempting' | 'idle';
	text: string;
} {
	const r = project.readiness;
	if (!r || !r.evaluated) return { state: 'idle', text: m.state_unknown() };
	if (!r.missing.length) return { state: 'finished', text: m.adminu_ready_to_run() };
	const needs = ORDER.filter((k) => r.missing.includes(k)).map((k) => REQUIREMENTS[k].need);
	return { state: 'preempting', text: m.adminu_needs({ list: list(needs) }) };
}

/** "a, b and c", in the page's language. */
export function list(words: string[]): string {
	return words.length < 2
		? (words[0] ?? '')
		: m.adminu_list_and({
				rest: words.slice(0, -1).join(m.adminu_list_separator()),
				last: words[words.length - 1]
			});
}

/** The security audit's events, in words. Reads (`.list`, `.read`) are left out of activity. */
const EVENTS: Record<string, () => string> = {
	'admin.account.link': m.adminu_event_admin_account_link,
	'admin.account.unlink': m.adminu_event_admin_account_unlink,
	'admin.platform.grant': m.adminu_event_admin_platform_grant,
	'admin.platform.revoke': m.adminu_event_admin_platform_revoke,
	'admin.provider.approve': m.adminu_event_admin_provider_approve,
	'admin.provider.revoke': m.adminu_event_admin_provider_revoke,
	'admin.platform_role.grant': m.adminu_event_admin_platform_role_grant,
	'admin.platform_role.revoke': m.adminu_event_admin_platform_role_revoke,
	'admin.email.test': m.adminu_event_admin_email_test,
	'session.created': m.adminu_event_session_created,
	'session.revoked': m.adminu_event_session_revoked,
	'user.deleted': m.adminu_event_user_deleted,
	'user.disabled': m.adminu_event_user_disabled,
	'user.enabled': m.adminu_event_user_enabled,
	'project.create': m.adminu_event_project_create,
	'project.delete': m.adminu_event_project_delete,
	'project.update': m.adminu_event_project_update,
	'project.transfer': m.adminu_event_project_transfer,
	'project.platform.default.set': m.adminu_event_project_platform_default_set,
	'project.limits.updated': m.adminu_event_project_limits_updated,
	'project.limits.cleared': m.adminu_event_project_limits_cleared,
	'platform.limit_ceiling.updated': m.adminu_event_platform_limit_ceiling_updated,
	'platform.limit_ceiling.cleared': m.adminu_event_platform_limit_ceiling_cleared,
	'member.invite': m.adminu_event_member_invite,
	'member.remove': m.adminu_event_member_remove,
	'member.role.change': m.adminu_event_member_role_change,
	'invitation.accept': m.adminu_event_invitation_accept,
	'invitation.decline': m.adminu_event_invitation_decline,
	'invitation.manage': m.adminu_event_invitation_manage,
	'auth.failed': m.adminu_event_auth_failed,
	'ci_access.requested': m.adminu_event_ci_access_requested,
	'ci_access.approved': m.adminu_event_ci_access_approved,
	'ci_access.rejected': m.adminu_event_ci_access_rejected,
	'ci_access.withdrawn': m.adminu_event_ci_access_withdrawn,
	'ci_access.expired': m.adminu_event_ci_access_expired,
	'ci_access.revoked': m.adminu_event_ci_access_revoked,
	'api_token.create': m.adminu_event_api_token_create,
	'api_token.rotate': m.adminu_event_api_token_rotate,
	'api_token.revoke': m.adminu_event_api_token_revoke
};

export const eventName = (e: AuditEvent) =>
	Object.hasOwn(EVENTS, e.event) ? EVENTS[e.event]() : e.event;

/** A change worth showing: not a read, which every page view records. */
export const isChange = (e: AuditEvent) => !/\.(list|read|policy|preview)$/.test(e.event);

/** "Refused" or "Failed" after a change that didn't happen. */
export const outcomeNote = (e: AuditEvent) =>
	e.outcome === 'denied'
		? m.adminu_outcome_refused()
		: e.outcome === 'failed'
			? m.state_failed()
			: null;

/**
 * A Platform change: posts it, reads the page again and says how it went; a failure throws its
 * sentence for the dialog (see `change`), and a lost admin role or session reads the shell again.
 */
export async function adminChange<T>(
	path: string,
	body: Record<string, unknown>,
	done: string | ((r: T) => string)
): Promise<T> {
	try {
		return await change(() => post<T>(path, body), done);
	} catch (failure) {
		revoked((failure as Error).cause);
		throw failure;
	}
}
