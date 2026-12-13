// `$app/paths` for component tests, which run without SvelteKit: the hash router's addresses.
export const resolve = (path: string) => `/console#${path}`;
