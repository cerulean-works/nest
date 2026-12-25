<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import Page from '#lib/components/Page.svelte';
	import { m } from '#lib/paraglide/messages.js';

	const title = $derived(
		page.status === 404 ? m.error_page_not_found() : m.error_something_wrong()
	);
</script>

<Page {title}>
	<EmptyState {title} tone={page.status === 404 ? 'muted' : 'error'}>
		{#snippet actions()}
			<Button variant="link" href={resolve('/')}>{m.common_back_home()}</Button>
		{/snippet}
	</EmptyState>
</Page>
