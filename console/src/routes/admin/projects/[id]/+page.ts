import { get } from '#lib/api.ts';
import { adminGet, isAdmin, isChange, nameOf } from '#lib/components/admin/admin.ts';
import { namesFor } from '#lib/components/admin/names.ts';
import type { AuditEvent, Platform, ProjectAccess } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent, params }) => {
	if (!(await isAdmin(parent))) return { access: null };
	const id = params.id;
	const [access, catalog, audit] = await Promise.all([
		adminGet<ProjectAccess>(`/api/admin/projects/${id}/access`, fetch),
		// The pickers fall back to typed fields without the catalog.
		get<{ platforms: Platform[] }>('/api/admin/platforms', fetch).catch(() => ({
			platforms: [] as Platform[]
		})),
		get<{ events: AuditEvent[] }>(
			`/api/admin/audit?project_id=${id}&changes=true&limit=50`,
			fetch
		).catch(() => null)
	]);
	const known: Record<string, string> = {};
	for (const m of access.members ?? []) known[m.user_id] = nameOf(m);
	if (access.project.owner) known[access.project.owner.id] = nameOf(access.project.owner);
	const events = audit ? audit.events.filter(isChange).slice(0, 20) : null;
	const names = events ? await namesFor(events, known, fetch) : known;
	return { access, catalog: catalog.platforms, events, names };
};
