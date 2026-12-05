<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import PageHeader from '#lib/components/PageHeader.svelte';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// The sidebar shows Platform only to those the server counts as platform administrators.
	const admin = $derived((page.data.shell as Shell).admin);
</script>

{#if admin}
	{@render children()}
{:else}
	<PageHeader title="Administration not available" />
	<main id="main" class="min-h-0 flex-1 overflow-y-auto" tabindex="-1">
		<EmptyState variant="onboarding" title="Administration not available">
			{#snippet lead()}Only platform administrators can do this.{/snippet}
			{#snippet actions()}
				<a href={resolve('/')} class="text-link underline-offset-3 hover:underline">Back to Home</a>
			{/snippet}
		</EmptyState>
	</main>
{/if}
