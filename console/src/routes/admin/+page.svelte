<script lang="ts">
	import PlusIcon from '@lucide/svelte/icons/plus';
	import { resolve } from '$app/paths';
	import { get, q } from '#lib/api.ts';
	import { revoked, statusOf, nameOf } from '#lib/components/admin/admin.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { day, describe } from '#lib/messages.ts';
	import type { AdminProject } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	type Listing = { projects: AdminProject[]; next_after: string | null };

	// The first page comes with the page; a search or "Load more" replaces or extends it here.
	let shown = $state<Listing | null>(null);
	let term = $state('');
	/** The query the listing shown was made for: Load more continues that one. */
	let applied = $state('');
	/** Bumped by each search: a page of an earlier listing is dropped when it lands. */
	let generation = 0;
	/** The newest request: only its answer, error or end may change the page. */
	let latest = 0;
	let pending = $state(false);
	let error = $state<string | null>(null);
	const listing = $derived(shown ?? data.first);

	async function fetchPage(text: string, after: string | null): Promise<Listing | null> {
		const params = [`limit=50`];
		if (text) params.push(`q=${q(text)}`);
		if (after) params.push(`after=${q(after)}`);
		const id = ++latest;
		pending = true;
		error = null;
		try {
			const page = await get<Listing>(`/api/admin/projects?${params.join('&')}`);
			return id === latest ? page : null;
		} catch (failure) {
			if (!revoked(failure) && id === latest) error = describe(failure);
			return null;
		} finally {
			if (id === latest) pending = false;
		}
	}

	async function search(text: string) {
		generation += 1;
		term = text;
		const page = await fetchPage(text, null);
		if (page && term === text) {
			shown = page;
			applied = text;
		}
	}

	async function more() {
		const from = listing;
		if (!from?.next_after) return;
		const mine = generation;
		const page = await fetchPage(applied, from.next_after);
		// Another search, or another Load more, since: this page belongs to a listing that's gone.
		if (!page || mine !== generation || listing !== from) return;
		const seen = new Set(from.projects.map((x) => x.id));
		shown = {
			projects: [...from.projects, ...page.projects.filter((x) => !seen.has(x.id))],
			next_after: page.next_after
		};
	}

	/** Names (ignoring case) that more than one listed Project has. */
	const twins = $derived(
		(() => {
			const names = (listing?.projects ?? []).map((p) => p.name.toLowerCase());
			return names.filter((n, i) => names.indexOf(n) !== i);
		})()
	);

	const COLUMNS: Column[] = [
		{ id: 'name', label: 'Project', fill: true },
		{ id: 'owner', label: 'Owner', from: 'sm' },
		{ id: 'members', label: 'Members', align: 'end', from: 'md' },
		{ id: 'status', label: 'Status' },
		{ id: 'created', label: 'Created', align: 'end', from: 'lg' }
	];
</script>

<Page title="All projects" trail={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#snippet actions()}
		<Button size="sm" href={resolve('/projects/new')}><PlusIcon /> New project</Button>
	{/snippet}
	{#if listing}
		<p class="mb-4 max-w-[40rem] text-[13px] text-muted-foreground">
			Every Project on this Nest. Open one to see what it still needs before its members can run
			work, and to set that up.
		</p>
		<div class="mb-5">
			<SearchBox
				id="project-search"
				label="Find a project"
				placeholder="Name, e.g. protein-folding"
				onsearch={search}
			/>
		</div>
		<DataTable
			columns={COLUMNS}
			rows={listing.projects}
			key={(p) => p.id}
			label={applied ? `Projects matching ${applied}` : 'All projects'}
		>
			{#snippet cell(p, id)}
				{#if id === 'name'}
					<a href={resolve('/admin/projects/[id]', { id: p.id })} class={[ROW_LINK, 'font-medium']}
						>{p.name}</a
					>
					{#if twins.includes(p.name.toLowerCase())}
						<!-- Names aren't unique: the start of the ID tells these apart. -->
						<span class="ml-1.5 font-mono text-xs text-muted-foreground">{p.id.slice(0, 8)}</span>
					{/if}
				{:else if id === 'owner'}
					{p.owner ? nameOf(p.owner) : '—'}
				{:else if id === 'members'}
					{p.member_count ?? '—'}
				{:else if id === 'status'}
					{@const s = statusOf(p)}
					<Status tone={s.tone}>{s.text}</Status>
				{:else}
					<span class="text-muted-foreground">{day(p.created_at)}</span>
				{/if}
			{/snippet}
			{#snippet empty()}
				{#if applied}
					No project matches “{applied}”.
				{:else}
					No projects yet. <a class="text-link hover:underline" href={resolve('/projects/new')}
						>Create the first one</a
					>.
				{/if}
			{/snippet}
			{#snippet footer()}
				{#if listing.next_after}
					<Button variant="outline" size="sm" {pending} onclick={more}>Load more</Button>
				{/if}
				<FormError {error} />
			{/snippet}
		</DataTable>
	{/if}
</Page>
