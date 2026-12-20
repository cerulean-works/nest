import { get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { Member, ProjectDetail, ProjectEvent } from '#lib/types.ts';
import type { PageLoad } from './$types';

// The three reads go out at once; the history counts only for a Project the caller can read.
export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const path = `/api/projects/${q(id)}`;
	const [project, history] = await Promise.all([
		attempt(get<ProjectDetail>(path, fetch)),
		attempt(
			Promise.all([
				get<{ events: ProjectEvent[] }>(`${path}/audit?limit=50`, fetch),
				get<{ members: Member[] }>(`${path}/members`, fetch)
			])
		)
	]);
	return { id, project, history: project.ok ? history : null };
};
