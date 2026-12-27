<script lang="ts">
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import PlatformsTable from '#lib/components/platform/PlatformsTable.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
</script>

<Page
	title={m.nav_platforms()}
	breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
	wide
>
	{#if data.platforms}
		<PlatformsTable platforms={data.platforms} />
	{/if}
</Page>
