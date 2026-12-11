<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Page from '#lib/components/Page.svelte';

	const title = $derived(page.status === 404 ? 'Page not found' : 'Something went wrong');
</script>

<Page {title}>
	<EmptyState {title} tone={page.status === 404 ? 'muted' : 'error'}>
		{#snippet actions()}
			<Button variant="link" href={resolve('/')}>Back to Home</Button>
		{/snippet}
	</EmptyState>
</Page>
