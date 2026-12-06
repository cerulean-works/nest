import { get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { ProjectLimits } from '#lib/types.ts';
import type { PageLoad } from './$types';

/** The Project's usage limits: every member reads them, its Owner and Admins change them. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const limits = await attempt(get<ProjectLimits>(`/api/projects/${q(id)}/limits`, fetch));
	return { id, limits };
};
