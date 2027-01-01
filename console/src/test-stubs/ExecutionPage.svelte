<script lang="ts">
	import type { Component, Snippet } from 'svelte';
	import Layout from '../routes/projects/[id]/executions/[eid]/+layout.svelte';
	import Page from '../routes/projects/[id]/executions/[eid]/+page.svelte';
	import type { PageProps } from '../routes/projects/[id]/executions/[eid]/$types';

	// Renders the execution detail page inside its own layout, as the app does, so tests exercise
	// the layout's per-execution key without SvelteKit. The route types also require the props
	// SvelteKit passes to layouts and pages; these components read only `data` and `$app/state`.
	let { data }: { data: PageProps['data'] } = $props();
	const LayoutHost = Layout as unknown as Component<{ children: Snippet }>;
	const PageHost = Page as unknown as Component<{ data: PageProps['data'] }>;
</script>

<LayoutHost>
	<PageHost {data} />
</LayoutHost>
