<script lang="ts">
	import PlatformDetail from '#lib/components/platform/PlatformDetail.svelte';
	import PlatformUnavailable from '#lib/components/platform/PlatformUnavailable.svelte';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
</script>

{#if data.platform}
	<PlatformDetail platform={data.platform} />
{:else}
	<PlatformUnavailable />
{/if}
