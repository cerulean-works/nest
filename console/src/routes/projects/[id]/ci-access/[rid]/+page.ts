import { get, q } from '#lib/api.ts';
import type { CIDetail } from '#lib/ci.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { PageLoad } from './$types';

/** One CI access request: once active, its workflow and its recent sign-ins and Executions. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const rid = params.rid.toLowerCase();
	const detail = await attempt(
		get<CIDetail>(`/api/projects/${q(id)}/ci-access/requests/${q(rid)}`, fetch)
	);
	return { id, rid, detail };
};
