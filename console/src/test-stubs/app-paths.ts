// `$app/paths` for component tests, which run without SvelteKit: the hash router's addresses.
export const resolve = (path: string, params?: Record<string, string | number>) =>
	`/console#${path.replace(/\[(\w+)\]/g, (_, key: string) => String(params?.[key] ?? `[${key}]`))}`;
