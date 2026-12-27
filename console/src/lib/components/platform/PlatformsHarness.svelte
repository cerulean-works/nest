<script lang="ts">
	import '../../../routes/layout.css';
	import Page from '#lib/components/Page.svelte';
	import PlatformsTable from './PlatformsTable.svelte';
	import type { Platform } from '#lib/types.ts';

	let { width, platforms }: { width: number; platforms: Platform[] } = $props();
</script>

<div data-testid="frame" style:width="{width}px" style:overflow="hidden">
	<Page title="Platforms" wide>
		<PlatformsTable {platforms} />
	</Page>
</div>
