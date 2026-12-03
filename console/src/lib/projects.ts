import type { Project } from './api.ts';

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
