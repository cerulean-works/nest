import { title } from '#lib/messages.ts';
import { m } from '#lib/paraglide/messages.js';

/** Roles a manager can give; the Owner role moves only by a transfer. */
export const ASSIGNABLE = ['admin', 'member', 'viewer'] as const;

const ROLES: Record<string, () => string> = {
	owner: m.role_owner,
	admin: m.role_admin,
	member: m.role_member,
	viewer: m.role_viewer
};

/** A Project role in words; one this Console doesn't know, as the server names it. */
export const roleLabel = (role: string): string =>
	Object.hasOwn(ROLES, role) ? ROLES[role]() : title(role);

export const ROLE_OPTIONS = ASSIGNABLE.map((r) => ({
	value: r,
	get label() {
		return roleLabel(r);
	}
}));

/** What each role allows, one line each, for the role pickers. */
export const roleHint = (): string => m.proj_role_hint();
