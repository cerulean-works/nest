import { ApiError, get, q } from '#lib/api.ts';
import { attempt } from '#lib/components/project/load.ts';
import {
	filtersFromUrl,
	listQuery,
	PAGE_SIZE,
	blocked,
	type ExecutionList
} from '#lib/executions.ts';
import { describe } from '#lib/messages.ts';
import type { Member } from '#lib/types.ts';
import type { PageLoad } from './$types';

/**
 * What a page URL asks for. The Console keeps the route in the address's hash
 * (`#/projects/<id>/executions?state=FAILED`), where the query follows the route inside the hash.
 */
function searchOf(url: URL): URLSearchParams {
	// `#/route?query#fragment`: the query ends at the fragment, if there is one.
	const route = url.hash.slice(1).split('#')[0];
	// From the first `?`: a second one is part of a value, which is not to be cut off.
	const at = route.indexOf('?');
	return new URLSearchParams(at < 0 ? url.search : route.slice(at + 1));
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
	// The members name the submitters to filter by. That read is refused for some sessions
	// and may fail as any read can: the listing doesn't depend on it, so the page then
	// offers no submitter filter (`members` is null).
	const reading = attempt(
		get<{ members: Member[] }>(`/api/projects/${q(id)}/members`, fetch)
	).catch(() => null);
	// A filter that can't be used: reading without it would answer a wider question than was asked.
	if (blocked(filters))
		return { id, filters, now, first: null, members: await reading, failure: null };
	try {
		const [first, members] = await Promise.all([attempt(get<ExecutionList>(path, fetch)), reading]);
		return { id, filters, now, first, members, failure: null };
	} catch (error) {
		// Said on the page, where the search stays usable: a read that failed is never shown as
		// a listing with nothing in it.
		const code = error instanceof ApiError ? error.code : null;
		return {
			id,
			filters,
			now,
			first: null,
			members: await reading,
			failure: { code, text: describe(error) }
		};
	}
};
