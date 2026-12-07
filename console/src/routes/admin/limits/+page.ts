import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { AdminLimits } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { limits: null };
	return { limits: await adminGet<AdminLimits>('/api/admin/limits', fetch) };
};
