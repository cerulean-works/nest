import { get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { Member, ProjectDetail, ProjectEvent } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const path = `/api/projects/${q(id)}`;
	const project = await attempt(get<ProjectDetail>(path, fetch));
	if (!project.ok) return { id, project, history: null };
	const history = await attempt(
		Promise.all([
			get<{ events: ProjectEvent[] }>(`${path}/audit?limit=50`, fetch),
			get<{ members: Member[] }>(`${path}/members`, fetch)
		])
	);
	return { id, project, history };
};
