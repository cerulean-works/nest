import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { AdminProject } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { first: null };
	const first = await adminGet<{ projects: AdminProject[]; next_after: string | null }>(
		'/api/admin/projects?limit=50',
		fetch
	);
	return { first };
};
