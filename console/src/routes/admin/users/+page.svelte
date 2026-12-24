<script lang="ts">
	import { Button, EmptyState, FormError, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { get, q } from '#lib/api.ts';
	import { nameOf, revoked, userStatusLabel } from '#lib/components/admin/admin.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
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
	/** `last_sign_in`: latest sign-in first, those who never signed in last (server-side). */
	let sort = $state<'joined' | 'last_sign_in'>('joined');
	const listing = $derived(shown ?? data.first);

	async function fetchPage(text: string, after: string | null): Promise<Listing | null> {
		const params = ['limit=50'];
		if (view === 'deleted') params.push('deleted=true');
		if (sort !== 'joined') params.push(`sort=${sort}`);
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

	function order(next: 'joined' | 'last_sign_in') {
		if (sort === next) return;
		sort = next;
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

	const columns: Column<DirectoryUser>[] = [
		{ id: 'name', label: m.adminu_col_name(), minWidth: 160, cell: nameCell },
		{ id: 'email', label: m.adminu_col_email(), from: 'sm', format: (u) => u.email ?? '' },
		{ id: 'status', label: m.adminu_col_status(), width: 110, cell: statusCell },
		{ id: 'roles', label: m.adminu_service_role(), from: 'sm', width: 140, cell: rolesCell },
		{
			id: 'signed-in',
			label: m.adminu_last_sign_in(),
			from: 'md',
			align: 'end',
			format: (u) => (u.last_sign_in_at ? day(u.last_sign_in_at) : m.adminu_never())
		},
		{
			id: 'joined',
			label: m.adminu_joined(),
			from: 'lg',
			align: 'end',
			format: (u) => day(u.created_at)
		}
	];
</script>

{#snippet nameCell(u: DirectoryUser)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{nameOf(u)}</span>
{/snippet}

{#snippet statusCell(u: DirectoryUser)}
	<StateMark
		state={u.status === 'active' ? 'finished' : u.status === 'deleted' ? 'idle' : 'failed'}
		label={userStatusLabel(u.status)}
	/>
{/snippet}

{#snippet rolesCell(u: DirectoryUser)}
	{#if u.platform_roles.includes('platform_admin')}
		<StateMark
			state={u.status === 'active' ? 'running' : 'idle'}
			label={m.adminu_platform_admin()}
		/>
	{/if}
{/snippet}

<Page title={m.nav_users()} breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}>
	{#if listing}
		<div class="mb-3 flex gap-1" role="group" aria-label={m.adminu_which_users()}>
			<Button
				size="sm"
				variant={view === 'current' ? 'secondary' : 'ghost'}
				aria-pressed={view === 'current'}
				onclick={() => show('current')}>{m.adminu_view_current()}</Button
			>
			<Button
				size="sm"
				variant={view === 'deleted' ? 'secondary' : 'ghost'}
				aria-pressed={view === 'deleted'}
				onclick={() => show('deleted')}>{m.adminu_status_deleted()}</Button
			>
			<div class="ml-auto flex gap-1" role="group" aria-label={m.adminu_sort_users_by()}>
				<Button
					size="sm"
					variant={sort === 'joined' ? 'secondary' : 'ghost'}
					aria-pressed={sort === 'joined'}
					onclick={() => order('joined')}>{m.adminu_joined()}</Button
				>
				<Button
					size="sm"
					variant={sort === 'last_sign_in' ? 'secondary' : 'ghost'}
					aria-pressed={sort === 'last_sign_in'}
					onclick={() => order('last_sign_in')}>{m.adminu_last_sign_in()}</Button
				>
			</div>
		</div>
		{#if view === 'deleted'}
			<p class="mb-3 max-w-2xl text-body text-muted-foreground" data-testid="deleted-view">
				{m.adminu_deleted_view_note()}
			</p>
		{/if}
		<div class="mb-2">
			<SearchBox
				id="user-search"
				label={m.adminu_find_person()}
				placeholder={m.adminu_search_placeholder({ example: 'ada@example.org' })}
				onsearch={search}
			/>
		</div>
		<Table
			label={view === 'deleted'
				? applied
					? m.adminu_table_deleted_matching({ term: applied })
					: m.adminu_table_deleted()
				: applied
					? m.adminu_table_users_matching({ term: applied })
					: m.nav_users()}
			{columns}
			rows={listing.users}
			key={(u) => u.id}
			href={(u) => resolve('/admin/users/[id]', { id: u.id })}
			rowLabel={nameOf}
		>
			{#snippet empty()}
				<EmptyState
					title={applied
						? m.adminu_nobody_matches({ term: applied })
						: view === 'deleted'
							? m.adminu_none_deleted()
							: m.adminu_nobody_signed_in()}
					class="py-4"
				/>
			{/snippet}
		</Table>
		<div class="flex items-center gap-3 pt-3">
			{#if listing.next_after}
				<Button size="sm" {pending} onclick={more}>{m.adminu_load_more()}</Button>
			{/if}
			<FormError {error} />
		</div>
	{/if}
</Page>
