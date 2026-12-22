/**
 * The query of a page's address. The Console routes in the hash (`/console#/admin/ci-access?status=all`),
 * so SvelteKit's `url.searchParams` reads the outer address, which has none.
 */
export const hashQuery = (url: URL) => new URLSearchParams(url.hash.split('?')[1] ?? '');
