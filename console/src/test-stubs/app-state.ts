// `$app/state` for component tests, which run without SvelteKit: a test puts in what its page reads.
export const page: { data: Record<string, unknown>; params: Record<string, string> } = {
	data: {},
	params: {}
};
