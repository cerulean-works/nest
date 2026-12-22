import type { CIAdminList } from '#lib/ci.ts';
import { hashQuery } from '#lib/hash.ts';
import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { PageLoad } from './$types';

/** CI access requests across Projects: pending first, or every one with `?status=all`. */
export const load: PageLoad = async ({ fetch, parent, url }) => {
	const status = hashQuery(url).get('status') === 'all' ? 'all' : 'pending';
	if (!(await isAdmin(parent))) return { status, list: null };
	const list = await adminGet<CIAdminList>(
		`/api/admin/ci-access?status=${status}&limit=200`,
		fetch
	);
	return { status, list };
};
