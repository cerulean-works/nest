<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// The sidebar shows Platform only to those the server counts as platform administrators.
	const admin = $derived((page.data.shell as Shell).admin);
</script>

{#if admin}
	{@render children()}
{:else}
	<Page title="Administration not available">
		<EmptyState
			icon="lock"
			title="Administration not available"
			description="Only platform administrators can do this."
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/')}>Back to Home</Button>
			{/snippet}
		</EmptyState>
	</Page>
{/if}
