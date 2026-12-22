<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Page from '#lib/components/Page.svelte';

	const missing = $derived(page.status === 404);
	const title = $derived(missing ? 'Page not found' : 'Something went wrong');
</script>

<!-- The header names the page; the empty state says what happened, not the title again. -->
<Page {title}>
	<EmptyState
		title={missing ? 'Nothing lives at this address' : 'This page couldn’t load'}
		tone={missing ? 'muted' : 'error'}
	>
		{#snippet actions()}
			<Button variant="link" href={resolve('/')}>Back to Home</Button>
		{/snippet}
	</EmptyState>
</Page>
