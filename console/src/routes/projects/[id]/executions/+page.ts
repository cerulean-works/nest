import { ApiError, get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import { listQuery, PAGE_SIZE, type ExecutionList } from '#lib/executions.ts';
import type { PageLoad } from './$types';

/** The Project's newest Executions on this Controller's Platform; filters and pages load in place. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	try {
		const first = await attempt(
			get<ExecutionList>(
				`/api/projects/${q(id)}/executions${listQuery({ limit: PAGE_SIZE })}`,
				fetch
			)
		);
		return { id, first, unavailable: false };
	} catch (error) {
		// This Nest keeps no Execution Registry: there is nothing to list, and the page says so.
		if (error instanceof ApiError && error.code === 'executions_unavailable')
			return { id, first: null, unavailable: true };
		throw error;
	}
};
