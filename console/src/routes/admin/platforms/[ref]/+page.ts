import { adminGet, isAdmin } from '#lib/components/admin/admin.ts';
import type { Platform } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, parent, params }) => {
	if (!(await isAdmin(parent))) return { platform: null };
	const { platforms } = await adminGet<{ platforms: Platform[] }>('/api/admin/platforms', fetch);
	const ref = params.ref;
	const platform = platforms.find((p) => p.slug === ref || p.id === ref) ?? null;
	return { platform };
};
