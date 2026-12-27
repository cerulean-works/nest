<script lang="ts">
	import { Button, Section } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { onMount } from 'svelte';
	import Page from '#lib/components/Page.svelte';
	import { describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import {
		readPlatformStorage,
		type PlatformStorageRead
	} from '#lib/components/platform/status.ts';
	import type { Platform } from '#lib/types.ts';
	import PlatformSummary from './PlatformSummary.svelte';
	import StorageHealth from './StorageHealth.svelte';

	interface Props {
		platform: Platform;
		/** The storage read; tests replace it to hold or fail the read. */
		loadStorage?: (slug: string) => Promise<PlatformStorageRead>;
	}

	let { platform, loadStorage = readPlatformStorage }: Props = $props();

	// The summary renders at once; storage arrives on its own, its failure kept to its section.
	let current = $state<PlatformStorageRead | null>(null);
	let refreshing = $state(false);
	let mounted = true;
	let latest = 0;

	async function fetchStorage() {
		const mine = ++latest;
		let result: PlatformStorageRead;
		try {
			result = await loadStorage(platform.slug);
		} catch (failure) {
			result = { storage: null, error: describe(failure) };
		}
		if (!mounted || mine !== latest) return;
		current = result;
	}

	async function refresh() {
		if (refreshing) return;
		refreshing = true;
		try {
			await fetchStorage();
		} finally {
			if (mounted) refreshing = false;
		}
	}

	onMount(() => {
		void fetchStorage();
		return () => {
			mounted = false;
		};
	});
</script>

<Page
	title={platform.display_name}
	breadcrumbs={[
		{ label: m.nav_platform(), href: resolve('/admin') },
		{ label: m.nav_platforms(), href: resolve('/admin/platforms') }
	]}
>
	{#snippet actions()}
		<Button size="bar" variant="quiet" icon="refresh-cw" pending={refreshing} onclick={refresh}>
			<span class="max-sm:sr-only">{m.common_refresh()}</span>
		</Button>
	{/snippet}
	<PlatformSummary {platform} />
	<Section id="storage-h" title={m.platforms_storage_title()}>
		<StorageHealth storage={current?.storage ?? null} error={current?.error ?? null} />
	</Section>
</Page>
