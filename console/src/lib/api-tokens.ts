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
	[ADMIN_SCOPE]: 'Platform-wide'
};

/** The lifetimes offered, in days: an administrator's usage scope lasts 90 at most. */
export const LIFETIMES = [7, 30, 90, 365] as const;
export const ADMIN_MAX_DAYS = 90;

/** Why a token was revoked, for its status's hint. */
const REVOKED: Record<string, string> = {
	owner: 'Revoked by its owner',
	admin: 'Revoked by an administrator',
	rotated: 'Replaced by a rotation',
	user_disabled: 'Revoked when its owner was disabled',
	user_deleted: 'Revoked when its owner was deleted',
	sessions_revoked: 'Revoked with all its owner’s sessions'
};

/** A short status word, and what it leaves out for its hint. */
export function stateOf(t: ApiToken): { tone: StateTone; text: string; detail: string } {
	if (t.state === 'revoked') {
		const detail = REVOKED[t.revoked_reason ?? ''] ?? 'Revoked';
		return { tone: 'idle', text: t.revoked_reason === 'rotated' ? 'Replaced' : 'Revoked', detail };
	}
	if (t.state === 'expired') return { tone: 'idle', text: 'Expired', detail: 'Expired' };
	return { tone: 'finished', text: 'Active', detail: 'Active' };
}

/**
 * What a token may read, in a few words: its Projects, then any scope beyond GPU usage,
 * which every token has.
 */
export function reach(t: ApiToken, names?: (id: string) => string | undefined): string {
	const extra = t.scopes.filter((s) => s !== USAGE_SCOPE).map((s) => SCOPES[s] ?? s);
	const n = t.project_ids.length;
	const projects = t.all_projects
		? 'All Projects'
		: n === 1 && names
			? (names(t.project_ids[0]) ?? 'A Project you left')
			: `${n} Project${n === 1 ? '' : 's'}`;
	return [projects, ...extra].join(' · ');
}

/** The part of a token's prefix that tells it apart (`nest_pat_` is on every one). */
export const tail = (t: ApiToken) => t.prefix.slice(t.prefix.lastIndexOf('_') + 1);

/** Active ones first, then newest first. */
export const byState = (a: ApiToken, b: ApiToken) =>
	Number(a.state !== 'active') - Number(b.state !== 'active') ||
	b.created_at.localeCompare(a.created_at);
