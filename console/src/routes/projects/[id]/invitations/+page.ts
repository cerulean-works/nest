import { get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import type { InviteLink, ProjectDetail, ProjectInvitation } from '#lib/types.ts';
import type { PageLoad } from './$types';

export const load: PageLoad = async ({ fetch, params }) => {
	const id = params.id.toLowerCase();
	const path = `/api/projects/${q(id)}`;
	const project = await attempt(get<ProjectDetail>(path, fetch));
	if (!project.ok) return { id, project, lists: null };
	// Only the Owner and Admins read these; the server refuses anyone else (403).
	const lists = await attempt(
		Promise.all([
			get<{ invitations: ProjectInvitation[] }>(`${path}/invitations`, fetch),
			get<{ invite_links: InviteLink[] }>(`${path}/invite-links`, fetch)
		])
	);
	return { id, project, lists };
};
