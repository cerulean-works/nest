<script lang="ts">
	import { Button, EmptyState, FormError, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { get, q } from '#lib/api.ts';
	import { revoked, statusOf, nameOf } from '#lib/components/admin/admin.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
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

	const columns: Column<AdminProject>[] = [
		{ id: 'name', label: m.common_project(), minWidth: 160, cell: nameCell },
		{
			id: 'owner',
			label: m.role_owner(),
			from: 'sm',
			format: (p) => (p.owner ? nameOf(p.owner) : '')
		},
		{
			id: 'members',
			label: m.nav_members(),
			from: 'md',
			align: 'end',
			format: (p) => String(p.member_count ?? '')
		},
		{ id: 'status', label: m.common_status(), cell: statusCell },
		{
			id: 'created',
			label: m.common_created(),
			from: 'lg',
			align: 'end',
			format: (p) => day(p.created_at)
		}
	];
</script>

{#snippet nameCell(p: AdminProject)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{p.name}</span>
		{#if twins.includes(p.name.toLowerCase())}
			<!-- Names aren't unique: the start of the ID tells these apart. -->
			<span class="ml-1.5 font-mono text-small text-muted-foreground">{p.id.slice(0, 8)}</span>
		{/if}
	</span>
{/snippet}

{#snippet statusCell(p: AdminProject)}
	{@const s = statusOf(p)}
	<StateMark state={s.state} label={s.text} />
{/snippet}

<Page
	title={m.nav_all_projects()}
	breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
>
	{#snippet actions()}
		<Button variant="primary" size="bar" icon="plus" href={resolve('/projects/new')}>
			{m.nav_new_project()}
		</Button>
	{/snippet}
	{#if listing}
		<div class="mb-2">
			<SearchBox
				id="project-search"
				label={m.admin_projects_find()}
				placeholder={m.admin_projects_placeholder()}
				onsearch={search}
			/>
		</div>
		<Table
			label={applied ? m.admin_projects_matching({ term: applied }) : m.nav_all_projects()}
			{columns}
			rows={listing.projects}
			key={(p) => p.id}
			href={(p) => resolve('/admin/projects/[id]', { id: p.id })}
			rowLabel={(p) => p.name}
		>
			{#snippet empty()}
				{#if applied}
					<EmptyState title={m.admin_projects_no_match({ term: applied })} class="py-4" />
				{:else}
					<EmptyState title={m.nav_no_projects()} class="py-4">
						{#snippet actions()}
							<Button variant="link" href={resolve('/projects/new')}
								>{m.admin_projects_create_first()}</Button
							>
						{/snippet}
					</EmptyState>
				{/if}
			{/snippet}
		</Table>
		<div class="flex items-center gap-3 pt-3">
			{#if listing.next_after}
				<Button size="sm" {pending} onclick={more}>{m.common_load_more()}</Button>
			{/if}
			<FormError {error} />
		</div>
	{/if}
</Page>
