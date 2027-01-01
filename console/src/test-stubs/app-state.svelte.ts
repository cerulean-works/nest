// `$app/state` for component tests, which run without SvelteKit: a test puts in what its page
// reads. Reactive, as the real `page` is, so a layout keyed on `page.params.eid` follows it.
export const page = $state<{ data: Record<string, unknown>; params: Record<string, string> }>({
	data: {},
	params: {}
});
