import type { StateTone } from '@cerulean-works/ui';
import { m } from './paraglide/messages.js';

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
export const SCOPES: Record<string, () => string> = {
	[USAGE_SCOPE]: m.nav_gpu_usage,
	[IDENTITY_SCOPE]: m.token_scope_identity,
	[ADMIN_SCOPE]: m.token_scope_admin
};

/** The lifetimes offered, in days: an administrator's usage scope lasts 90 at most. */
export const LIFETIMES = [7, 30, 90, 365] as const;
export const ADMIN_MAX_DAYS = 90;

/** Why a token was revoked, for its status's hint. */
const REVOKED: Record<string, () => string> = {
	owner: m.token_revoked_owner,
	admin: m.token_revoked_admin,
	rotated: m.token_revoked_rotated,
	user_disabled: m.token_revoked_user_disabled,
	user_deleted: m.token_revoked_user_deleted,
	sessions_revoked: m.token_revoked_sessions
};

/** A short status word, and what it leaves out for its hint. */
export function stateOf(t: ApiToken): { tone: StateTone; text: string; detail: string } {
	if (t.state === 'revoked') {
		const reason = t.revoked_reason ?? '';
		const detail = Object.hasOwn(REVOKED, reason) ? REVOKED[reason]() : m.token_state_revoked();
		const text = reason === 'rotated' ? m.token_state_replaced() : m.token_state_revoked();
		return { tone: 'idle', text, detail };
	}
	if (t.state === 'expired') {
		const text = m.token_state_expired();
		return { tone: 'idle', text, detail: text };
	}
	const text = m.token_state_active();
	return { tone: 'finished', text, detail: text };
}

/**
 * What a token may read, in a few words: its Projects, then any scope beyond GPU usage,
 * which every token has.
 */
export function reach(t: ApiToken, names?: (id: string) => string | undefined): string {
	const extra = t.scopes
		.filter((s) => s !== USAGE_SCOPE)
		.map((s) => (Object.hasOwn(SCOPES, s) ? SCOPES[s]() : s));
	const n = t.project_ids.length;
	const projects = t.all_projects
		? m.token_all_projects()
		: n === 1 && names
			? (names(t.project_ids[0]) ?? m.token_left_project())
			: (n === 1 ? m.token_projects_one : m.token_projects_other)({ count: String(n) });
	return [projects, ...extra].join(' · ');
}

/** The part of a token's prefix that tells it apart (`nest_pat_` is on every one). */
export const tail = (t: ApiToken) => t.prefix.slice(t.prefix.lastIndexOf('_') + 1);

/** Active ones first, then newest first. */
export const byState = (a: ApiToken, b: ApiToken) =>
	Number(a.state !== 'active') - Number(b.state !== 'active') ||
	b.created_at.localeCompare(a.created_at);
