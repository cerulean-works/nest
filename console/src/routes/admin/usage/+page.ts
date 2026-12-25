import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { AdminUsage } from '#lib/usage.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { usage: null };
	return { usage: await adminGet<AdminUsage>('/api/admin/usage', fetch) };
};
