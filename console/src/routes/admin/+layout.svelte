<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// The sidebar shows Platform only to those the server counts as platform administrators.
	const admin = $derived((page.data.shell as Shell).admin);
</script>

{#if admin}
	{@render children()}
{:else}
	<Page title={m.admin_unavailable_title()}>
		<EmptyState
			icon="lock"
			title={m.admin_unavailable_title()}
			description={m.admin_unavailable_description()}
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/')}>{m.common_back_home()}</Button>
			{/snippet}
		</EmptyState>
	</Page>
{/if}
