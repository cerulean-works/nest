import { redirect } from '@sveltejs/kit';
import { resolve } from '$app/paths';
import type { PageLoad } from './$types';

// The old Console's address for a Project's members (`#/projects/<id>/members`), kept for
// bookmarks: Members is the Project's own page now.
export const load: PageLoad = ({ params }) =>
	redirect(307, resolve('/projects/[id]', { id: params.id }));
