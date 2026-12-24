<script lang="ts">
	import { resolve } from '$app/paths';
	import ApiTokenTable from '#lib/components/admin/ApiTokenTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
</script>

{#if data.tokens}
	<Page
		title={m.nav_all_api_tokens()}
		breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
	>
		<ApiTokenTable tokens={data.tokens} label={m.token_everyone()} />
	</Page>
{/if}
