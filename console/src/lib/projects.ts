import type { Project } from './api.ts';
import { when } from './messages.ts';

/** Roles that manage a Project's members and invitations. */
export const MANAGERS: readonly string[] = ['owner', 'admin'];

/**
 * A label that tells the caller's Projects apart: the name, and the start of the ID when several
 * share that name (ignoring case), long enough to be unique among them. The old Console's rule.
 */
export function labelOf(project: Project, all: readonly Project[]): string {
	const twins = all.filter((p) => p.name.toLowerCase() === project.name.toLowerCase());
	if (twins.length < 2) return project.name;
	let size = 8;
	while (
		size < project.id.length &&
		twins.some((p) => p.id !== project.id && p.id.slice(0, size) === project.id.slice(0, size))
	)
		size += 1;
	return `${project.name} (${project.id.slice(0, size)})`;
}

export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/**
 * How a platform administrator's time-limited support access (#335) is shown in a member list,
 * "Support access (expires 12 Dec 2026, 14:05)"; `null` for an ordinary membership.
 */
export function supportLabel(expires: string | null | undefined): string | null {
	return expires ? `Support access (expires ${when(expires)})` : null;
}

/** Longest support access, in hours: seven days, as the server enforces. */
export const SUPPORT_MAX_HOURS = 168;
/** Support access's default length, in hours. */
export const SUPPORT_DEFAULT_HOURS = 24;

/** How a member is named in lists: the display name, else a placeholder. */
export function memberName(m: { display_name: string | null }): string {
	return m.display_name || 'Unnamed user';
}

/** Whether a member matches what was typed in the members search: name or email, any case. */
export function matchesMember(
	m: { display_name: string | null; email?: string | null },
	query: string
): boolean {
	const needle = query.trim().toLowerCase();
	if (!needle) return true;
	return [m.display_name ?? '', m.email ?? ''].some((v) => v.toLowerCase().includes(needle));
}
