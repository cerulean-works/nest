import { error } from '@sveltejs/kit';
import { UUID } from '#lib/projects.ts';
import type { LayoutLoad } from './$types';

/** A Project's ID: any other value in its place is a page that doesn't exist. */
export const load: LayoutLoad = ({ params }) => {
	// i18n-ignore: the error page shows its own words for a 404, never this message
	if (!UUID.test(params.id)) error(404, 'Not found');
};
