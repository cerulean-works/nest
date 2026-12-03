import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { DirectoryUser } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { first: null };
	const first = await adminGet<{ users: DirectoryUser[]; next_after: string | null }>(
		'/api/admin/users?limit=50',
		fetch
	);
	return { first };
};
