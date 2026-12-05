<script lang="ts">
	import { resolve } from '$app/paths';
	import { get, q } from '#lib/api.ts';
	import { nameOf, revoked } from '#lib/components/admin/admin.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { day, describe, title } from '#lib/messages.ts';
	import type { DirectoryUser } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	type Listing = { users: DirectoryUser[]; next_after: string | null };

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
	/** `deleted` lists deleted users only, as history; they're hidden everywhere else. */
	let view = $state<'current' | 'deleted'>('current');
	const listing = $derived(shown ?? data.first);

	async function fetchPage(text: string, after: string | null): Promise<Listing | null> {
		const params = ['limit=50'];
		if (view === 'deleted') params.push('deleted=true');
		if (text) params.push(`q=${q(text)}`);
		if (after) params.push(`after=${q(after)}`);
		const id = ++latest;
		pending = true;
		error = null;
		try {
			const page = await get<Listing>(`/api/admin/users?${params.join('&')}`);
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
		// One letter matches nearly everyone, and the server asks for two.
		const wanted = text.length === 1 ? '' : text;
		term = wanted;
		const page = await fetchPage(wanted, null);
		if (page && term === wanted) {
			shown = page;
			applied = wanted;
		}
	}

	function show(next: 'current' | 'deleted') {
		if (view === next) return;
		view = next;
		void search(term);
	}

	async function more() {
		const from = listing;
		if (!from?.next_after) return;
		const mine = generation;
		const page = await fetchPage(applied, from.next_after);
		// Another search, or another Load more, since: this page belongs to a listing that's gone.
		if (!page || mine !== generation || listing !== from) return;
		const seen = new Set(from.users.map((x) => x.id));
		shown = {
			users: [...from.users, ...page.users.filter((x) => !seen.has(x.id))],
			next_after: page.next_after
		};
	}

	const COLUMNS: Column[] = [
		{ id: 'name', label: 'Name', fill: true },
		{ id: 'email', label: 'Email', from: 'sm' },
		{ id: 'status', label: 'Status' },
		{ id: 'roles', label: 'Service role', from: 'sm' },
		{ id: 'joined', label: 'Joined', align: 'end', from: 'lg' }
	];
</script>

<Page title="Users" trail={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#if listing}
		<p class="mb-4 max-w-[40rem] text-[13px] text-muted-foreground">
			Everyone who has signed in to this Nest. Open someone to see their Projects and recent
			activity. People appear here after their first sign-in.
		</p>
		<div class="mb-3 flex gap-1" role="group" aria-label="Which users">
			<Button
				size="sm"
				variant={view === 'current' ? 'secondary' : 'ghost'}
				aria-pressed={view === 'current'}
				onclick={() => show('current')}>Current</Button
			>
			<Button
				size="sm"
				variant={view === 'deleted' ? 'secondary' : 'ghost'}
				aria-pressed={view === 'deleted'}
				onclick={() => show('deleted')}>Deleted</Button
			>
		</div>
		{#if view === 'deleted'}
			<p class="mb-3 max-w-[40rem] text-[13px] text-muted-foreground" data-testid="deleted-view">
				Deleted users, kept as records. They can’t sign in and don’t appear anywhere else.
			</p>
		{/if}
		<div class="mb-5">
			<SearchBox
				id="user-search"
				label="Find a person"
				placeholder="Name or email, e.g. ada@example.org"
				onsearch={search}
			/>
		</div>
		<DataTable
			columns={COLUMNS}
			rows={listing.users}
			key={(u) => u.id}
			label={(view === 'deleted' ? 'Deleted users' : 'Users') +
				(applied ? ` matching ${applied}` : '')}
		>
			{#snippet cell(u, id)}
				{#if id === 'name'}
					<a href={resolve('/admin/users/[id]', { id: u.id })} class={[ROW_LINK, 'font-medium']}
						>{nameOf(u)}</a
					>
				{:else if id === 'email'}
					<span class="text-muted-foreground">{u.email ?? '—'}</span>
				{:else if id === 'status'}
					<Status tone={u.status === 'active' ? 'ok' : u.status === 'deleted' ? 'plain' : 'bad'}
						>{title(u.status)}</Status
					>
				{:else if id === 'roles'}
					{#if u.platform_roles.includes('platform_admin')}
						<Status tone={u.status === 'active' ? 'info' : 'plain'}>Platform admin</Status>
					{:else}
						<span class="text-muted-foreground">—</span>
					{/if}
				{:else}
					<span class="text-muted-foreground">{day(u.created_at)}</span>
				{/if}
			{/snippet}
			{#snippet empty()}
				{applied
					? `Nobody matches “${applied}”.`
					: view === 'deleted'
						? 'No user has been deleted.'
						: 'Nobody has signed in yet.'}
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
