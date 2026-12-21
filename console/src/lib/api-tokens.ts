import type { StateTone } from '@cerulean-works/ui';

/**
 * Personal API tokens (#457), from `/api/account/api-tokens` and `/api/admin/api-tokens`. A
 * token never comes back after it is made: only its prefix, which names it in a list.
 */

export const USAGE_SCOPE = 'usage.read';
export const IDENTITY_SCOPE = 'users.read_identity';
export const ADMIN_SCOPE = 'admin.usage.read';

export interface ApiToken {
	id: string;
	user_id: string;
	name: string;
	prefix: string;
	scopes: string[];
	all_projects: boolean;
	project_ids: string[];
	created_at: string;
	expires_at: string;
	last_used_at: string | null;
	revoked_at: string | null;
	revoked_reason: string | null;
	rotated_from: string | null;
	state: 'active' | 'expired' | 'revoked';
}

/** A token as made or rotated: the value, shown this once. */
export interface IssuedToken extends ApiToken {
	value: string;
}

/** A token in an administrator's list, with its owner. */
export interface AdminApiToken extends ApiToken {
	owner: { display_name: string | null; email: string | null };
}

/** The scopes a token can carry, said plainly; `usage.read` is always one. */
export const SCOPES: Record<string, string> = {
	[USAGE_SCOPE]: 'GPU usage',
	[IDENTITY_SCOPE]: 'Names and emails',
	[ADMIN_SCOPE]: 'Every Project’s usage'
};

/** The lifetimes offered, in days: an administrator's usage scope lasts 90 at most. */
export const LIFETIMES = [7, 30, 90, 365] as const;
export const ADMIN_MAX_DAYS = 90;

const REVOKED: Record<string, string> = {
	owner: 'Revoked',
	admin: 'Revoked by an administrator',
	rotated: 'Replaced',
	user_disabled: 'Revoked: user disabled',
	user_deleted: 'Revoked: user deleted',
	sessions_revoked: 'Revoked with all sessions'
};

export function stateOf(t: ApiToken): { tone: StateTone; text: string } {
	if (t.state === 'revoked')
		return { tone: 'idle', text: REVOKED[t.revoked_reason ?? ''] ?? 'Revoked' };
	if (t.state === 'expired') return { tone: 'idle', text: 'Expired' };
	return { tone: 'finished', text: 'Active' };
}

/** What a token may read, in a few words. */
export function reach(t: ApiToken, names: (id: string) => string | undefined): string {
	const scopes = t.scopes.map((s) => SCOPES[s] ?? s).join(', ');
	if (t.all_projects) return `${scopes} · all Projects`;
	const projects = t.project_ids.map((id) => names(id) ?? 'a Project you left');
	return `${scopes} · ${projects.length === 1 ? projects[0] : `${projects.length} Projects`}`;
}

/** Active ones first, then newest first. */
export const byState = (a: ApiToken, b: ApiToken) =>
	Number(a.state !== 'active') - Number(b.state !== 'active') ||
	b.created_at.localeCompare(a.created_at);
