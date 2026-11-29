<script lang="ts">
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Placeholder from '#lib/components/Placeholder.svelte';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// The sidebar shows Platform only to those the server counts as platform administrators.
	const admin = $derived((page.data.shell as Shell).admin);
</script>

{#if admin}
	{@render children()}
{:else}
	<Placeholder
		title="Administration not available"
		lead="Only platform administrators can do this."
		legacy={null}
	/>
{/if}
