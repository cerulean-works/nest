<script lang="ts">
	import ApiTokenTable from '#lib/components/admin/ApiTokenTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
</script>

{#if data.tokens}
	<Page title="API tokens">
		<ApiTokenTable tokens={data.tokens} label="Everyone’s API tokens" />
	</Page>
{/if}
