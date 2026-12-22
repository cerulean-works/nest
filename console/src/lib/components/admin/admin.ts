import { error } from '@sveltejs/kit';
import { invalidate } from '$app/navigation';
import { ApiError, get, post, SHELL, SignedOut, type Shell } from '#lib/api.ts';
import { change } from '#lib/change.ts';
import { describe } from '#lib/messages.ts';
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
	p?.display_name || p?.email || 'Unnamed user';

/** What each requirement is called, short, and what it means, for someone new to Nest. */
export const REQUIREMENTS: Record<Requirement, { label: string; need: string; gloss: string }> = {
	provider: {
		label: 'Provider approval',
		need: 'provider approval',
		gloss: 'The operator’s sign-off that this project may use this Controller’s HPC provider.'
	},
	platform: {
		label: 'Platform granted',
		need: 'a platform grant',
		gloss: 'The HPC system (cluster) the project may run work on.'
	},
	account: {
		label: 'Default Slurm account',
		need: 'a Slurm account',
		gloss: 'The account on that platform that the project’s work is charged to.'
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

/**
 * A Project's state in a list: a StateMark's state (marked only when it needs a look), a short
 * text that fits a cell, and what it needs in a sentence (the cell's hint).
 */
export function statusOf(project: AdminProject): {
	state: 'preempting' | 'idle';
	text: string;
	needs?: string;
} {
	const r = project.readiness;
	if (!r || !r.evaluated) return { state: 'idle', text: 'Not reported' };
	if (!r.missing.length) return { state: 'idle', text: 'Ready to run' };
	const needs = ORDER.filter((k) => r.missing.includes(k)).map((k) => REQUIREMENTS[k].need);
	return { state: 'preempting', text: 'Not ready to run', needs: `Needs ${list(needs)}` };
}

/** "a, b and c". */
export function list(words: string[]): string {
	return words.length < 2
		? (words[0] ?? '')
		: `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`;
}

/** The security audit's events, in words. Reads (`.list`, `.read`) are left out of activity. */
const EVENTS: Record<string, string> = {
	'admin.account.link': 'Slurm account linked',
	'admin.account.unlink': 'Slurm account unlinked',
	'admin.platform.grant': 'Platform granted',
	'admin.platform.revoke': 'Platform revoked',
	'admin.provider.approve': 'Provider approved',
	'admin.provider.revoke': 'Provider approval revoked',
	'admin.platform_role.grant': 'Made platform administrator',
	'admin.platform_role.revoke': 'Platform administrator role removed',
	'admin.email.test': 'Test email queued',
	'session.created': 'Signed in',
	'session.revoked': 'Session ended',
	'user.deleted': 'User deleted',
	'user.disabled': 'User disabled',
	'user.enabled': 'User enabled',
	'project.create': 'Project created',
	'project.delete': 'Project deleted',
	'project.update': 'Project renamed',
	'project.transfer': 'Ownership transferred',
	'project.platform.default.set': 'Default platform set',
	'project.limits.updated': 'Usage limit set',
	'project.limits.cleared': 'Usage limit cleared',
	'platform.limit_ceiling.updated': 'Platform ceiling set',
	'platform.limit_ceiling.cleared': 'Platform ceiling cleared',
	'member.invite': 'Invitation sent',
	'member.remove': 'Member removed',
	'member.role.change': 'Role changed',
	'invitation.accept': 'Invitation accepted',
	'invitation.decline': 'Invitation declined',
	'invitation.manage': 'Invitation changed',
	'auth.failed': 'Sign-in failed',
	'ci_access.requested': 'CI access requested',
	'ci_access.approved': 'CI access approved',
	'ci_access.rejected': 'CI access rejected',
	'ci_access.withdrawn': 'CI access request withdrawn',
	'ci_access.expired': 'CI access request expired',
	'ci_access.revoked': 'CI access revoked',
	'api_token.create': 'API token created',
	'api_token.rotate': 'API token rotated',
	'api_token.revoke': 'API token revoked',
	// Written by the database as rows change.
	'invitation.created': 'Invitation created',
	'invitation.email_queued': 'Invitation email queued',
	'invitation.email_failed': 'Invitation email failed',
	'invitation.email_requeued': 'Invitation email sent again',
	'invitation.token_issued': 'Invitation link issued',
	'invite_link.created': 'Invite link created',
	'invite_link.redeemed': 'Invite link used',
	'invite_link.exhausted': 'Invite link used up',
	'invite_link.revoked': 'Invite link revoked',
	'platform.grant.added': 'Platform granted',
	'platform.grant.removed': 'Platform revoked',
	'provider.approval.granted': 'Provider approved',
	'provider.approval.revoked': 'Provider approval revoked',
	'slurm_account.link.added': 'Slurm account linked',
	'slurm_account.link.changed': 'Slurm account link changed',
	'slurm_account.link.removed': 'Slurm account unlinked',
	'project.default_platform.set': 'Default platform set',
	'project.default_platform.cleared': 'Default platform cleared',
	'project.slurm_defaults.set': 'Slurm defaults set',
	'project.slurm_defaults.cleared': 'Slurm defaults cleared',
	'project.support_access.granted': 'Support access started',
	'project.support_access.ended': 'Support access ended',
	'project.support_access.role_changed': 'Support access role changed',
	'project.authority_policy.set': 'Run identity policy set',
	'service_principal.limits_changed': 'Session limit changed'
};

/** A key with no words of its own, as a sentence: `slurm_account.gpu_type.added` → "Slurm account gpu type added". */
function sentence(key: string): string {
	const words = key.replace(/[._]+/g, ' ').trim();
	return words.charAt(0).toUpperCase() + words.slice(1);
}

export const eventName = (e: AuditEvent) => EVENTS[e.event] ?? sentence(e.event);

/** A change worth showing: not a read, which every page view records. */
export const isChange = (e: AuditEvent) => !/\.(list|read|policy|preview)$/.test(e.event);

/** "Refused" or "Failed" after a change that didn't happen. */
export const outcomeNote = (e: AuditEvent) =>
	e.outcome === 'denied' ? 'Refused' : e.outcome === 'failed' ? 'Failed' : null;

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
