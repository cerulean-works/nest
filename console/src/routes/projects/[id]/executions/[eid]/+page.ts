import { error } from '@sveltejs/kit';
import { ApiError, get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import { withInterconnectShape, type ExecutionDetail } from '#lib/executions.ts';
import type { PageLoad } from './$types';

/** One Execution: its state (refreshed from Slurm), attempts and what the caller may do. */
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const eid = params.eid.toLowerCase();
	// i18n-ignore: the error page shows its own words for a 404, never this message
	if (!/^[0-9a-f]{32}$/.test(eid)) error(404, 'Not found');
	try {
		const detail = await attempt(
			get<ExecutionDetail>(`/api/projects/${q(id)}/executions/${q(eid)}`, fetch).then(
				withInterconnectShape
			)
		);
		return { id, eid, detail, unavailable: false };
	} catch (failure) {
		if (failure instanceof ApiError && failure.code === 'executions_unavailable')
			return { id, eid, detail: null, unavailable: true };
		throw failure;
	}
};
