import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { RuntimeSettings } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { settings: null };
	return { settings: await adminGet<RuntimeSettings>('/api/admin/settings', fetch) };
};
