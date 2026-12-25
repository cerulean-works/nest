import { get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { ProjectUsage } from '#lib/usage.ts';
import type { PageLoad } from './$types';

/** The Project's GPU-hours: every member reads the total, its Owner and Admins each member's. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const usage = await attempt(get<ProjectUsage>(`/api/projects/${q(id)}/usage`, fetch));
	return { id, usage };
};
