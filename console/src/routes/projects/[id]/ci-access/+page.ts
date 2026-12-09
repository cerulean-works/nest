import { get, q } from '#lib/api.ts';
import type { CIProjectView } from '#lib/ci.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { PageLoad } from './$types';

/** The Project's CI access requests: its Owner and Admins only, as the server decides. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const ci = await attempt(get<CIProjectView>(`/api/projects/${q(id)}/ci-access`, fetch));
	return { id, ci };
};
