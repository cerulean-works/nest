import { ApiError, get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import { filtersFromUrl, listQuery, PAGE_SIZE, type ExecutionList } from '#lib/executions.ts';
import { describe } from '#lib/messages.ts';
import type { PageLoad } from './$types';

/**
 * What a page URL asks for. The Console keeps the route in the address's hash
 * (`#/projects/<id>/executions?state=FAILED`), where the query follows the route inside the hash.
 */
function searchOf(url: URL): URLSearchParams {
	// `#/route?query#fragment`: the query ends at the fragment, if there is one.
	const query = url.hash.slice(1).split('?')[1]?.split('#')[0];
	return new URLSearchParams(query ?? url.search);
}

/**
 * The Project's newest Executions on this Controller's Platform, narrowed by the filters the page
 * URL names; further pages are read in place.
 */
export const load: PageLoad = async ({ fetch, params, url }) => {
	const id = params.id.toLowerCase();
	const filters = filtersFromUrl(searchOf(url));
	// One `now` for every page of this listing: the server gives a page token only to the
	// filters, and the range as `now` fixed it, that it was made for.
	const now = Date.now();
	const path = `/api/projects/${q(id)}/executions${listQuery({ ...filters, limit: PAGE_SIZE }, now)}`;
	try {
		const first = await attempt(get<ExecutionList>(path, fetch));
		return { id, filters, now, first, failure: null };
	} catch (error) {
		// Said on the page, where the search stays usable: a read that failed is never shown as
		// a listing with nothing in it.
		const code = error instanceof ApiError ? error.code : null;
		return { id, filters, now, first: null, failure: { code, text: describe(error) } };
	}
};
