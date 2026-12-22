import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import { hashQuery } from '#lib/hash.ts';
import type { DirectoryUser } from '#lib/types.ts';
import type { PageLoad } from './$types';

/** The user directory: current users, or with `?view=deleted` the deleted ones, kept as records. */
export const load: PageLoad = async ({ fetch, parent, url }) => {
	const view = hashQuery(url).get('view') === 'deleted' ? 'deleted' : 'current';
	if (!(await isAdmin(parent))) return { view, first: null };
	const first = await adminGet<{ users: DirectoryUser[]; next_after: string | null }>(
		`/api/admin/users?limit=50${view === 'deleted' ? '&deleted=true' : ''}`,
		fetch
	);
	return { view, first };
};
