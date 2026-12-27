<script lang="ts">
	import '../../../routes/layout.css';
	import Page from '#lib/components/Page.svelte';
	import InterconnectTrend from './InterconnectTrend.svelte';
	import type { InterconnectResult } from '#lib/types.ts';

	let {
		width,
		results,
		error = null
	}: {
		width: number;
		results: InterconnectResult[] | null;
		error?: string | null;
	} = $props();
</script>

<div data-testid="frame" style:width="{width}px" style:overflow="hidden">
	<Page title="Platform" wide>
		<InterconnectTrend {results} {error} />
	</Page>
</div>
