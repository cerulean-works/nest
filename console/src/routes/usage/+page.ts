import { get } from '#lib/api.ts';
import type { OwnUsage } from '#lib/usage.ts';
import type { PageLoad } from './$types';

/** The signed-in User's own GPU-hours, over the last 30 days to start. */
export const load: PageLoad = async ({ fetch }) => ({
	usage: await get<OwnUsage>('/api/usage', fetch)
});
