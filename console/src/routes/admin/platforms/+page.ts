import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { Platform } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent }) => {
	if (!(await isAdmin(parent))) return { platforms: null };
	const answer = await adminGet<{ platforms: Platform[] }>('/api/admin/platforms', fetch);
	return { platforms: answer.platforms };
};
