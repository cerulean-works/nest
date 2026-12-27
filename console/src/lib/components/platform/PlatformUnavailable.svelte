<script lang="ts">
	import { Button, EmptyState } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import { m } from '#lib/paraglide/messages.js';
</script>

<Page
	title={m.platforms_not_available()}
	breadcrumbs={[
		{ label: m.nav_platform(), href: resolve('/admin') },
		{ label: m.nav_platforms(), href: resolve('/admin/platforms') }
	]}
>
	<EmptyState icon="server" title={m.platforms_missing()}>
		{#snippet actions()}
			<Button variant="link" href={resolve('/admin/platforms')}>{m.platforms_back()}</Button>
		{/snippet}
	</EmptyState>
</Page>
