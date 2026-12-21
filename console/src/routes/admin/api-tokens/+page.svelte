<script lang="ts">
	import { resolve } from '$app/paths';
	import ApiTokenTable from '#lib/components/admin/ApiTokenTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
</script>

{#if data.tokens}
	<Page title="All API tokens" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]}>
		<ApiTokenTable tokens={data.tokens} label="Everyone’s API tokens" />
	</Page>
{/if}
