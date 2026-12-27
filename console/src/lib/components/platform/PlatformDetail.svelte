<script lang="ts">
	import { Button, Section } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { onMount } from 'svelte';
	import Page from '#lib/components/Page.svelte';
	import { describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import {
		readPlatformInterconnect,
		readPlatformStorage,
		type PlatformInterconnectRead,
		type PlatformStorageRead
	} from '#lib/components/platform/status.ts';
	import type { Platform } from '#lib/types.ts';
	import InterconnectTrend from './InterconnectTrend.svelte';
	import PlatformSummary from './PlatformSummary.svelte';
	import StorageHealth from './StorageHealth.svelte';

	interface Props {
		platform: Platform;
		/** The storage read; tests replace it to hold or fail the read. */
		loadStorage?: (slug: string) => Promise<PlatformStorageRead>;
		/** The interconnect read; tests replace it to hold or fail the read. */
		loadInterconnect?: (slug: string) => Promise<PlatformInterconnectRead>;
	}

	let {
		platform,
		loadStorage = readPlatformStorage,
		loadInterconnect = readPlatformInterconnect
	}: Props = $props();

	// The summary renders at once; each section arrives on its own, its failure kept to itself.
	let storage = $state<PlatformStorageRead | null>(null);
	let interconnect = $state<PlatformInterconnectRead | null>(null);
	let refreshing = $state(false);
	let mounted = true;
	let latestStorage = 0;
	let latestInterconnect = 0;

	async function fetchStorage() {
		const mine = ++latestStorage;
		let result: PlatformStorageRead;
		try {
			result = await loadStorage(platform.slug);
		} catch (failure) {
			result = { storage: null, error: describe(failure) };
		}
		if (!mounted || mine !== latestStorage) return;
		storage = result;
	}

	async function fetchInterconnect() {
		const mine = ++latestInterconnect;
		let result: PlatformInterconnectRead;
		try {
			result = await loadInterconnect(platform.slug);
		} catch (failure) {
			result = { results: null, error: describe(failure) };
		}
		if (!mounted || mine !== latestInterconnect) return;
		interconnect = result;
	}

	async function refresh() {
		if (refreshing) return;
		refreshing = true;
		try {
			await Promise.all([fetchStorage(), fetchInterconnect()]);
		} finally {
			if (mounted) refreshing = false;
		}
	}

	onMount(() => {
		void fetchStorage();
		void fetchInterconnect();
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
		<StorageHealth storage={storage?.storage ?? null} error={storage?.error ?? null} />
	</Section>
	<Section
		id="interconnect-h"
		title={m.platforms_interconnect_title()}
		count={interconnect?.results?.length || null}
	>
		<InterconnectTrend
			results={interconnect?.results ?? null}
			error={interconnect?.error ?? null}
		/>
	</Section>
</Page>
