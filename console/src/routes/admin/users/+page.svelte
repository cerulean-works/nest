<script lang="ts">
	import { Button, EmptyState, FormError, Segmented, StateMark, ViewBar } from '@cerulean-works/ui';
	import { untrack } from 'svelte';
	import { resolve } from '$app/paths';
	import { get, q } from '#lib/api.ts';
	import { nameOf, revoked } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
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
	const view = $derived(data.view);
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

	// Another view is another listing: the one read with the page (in join order), or the search
	// and order chosen so far, read again for it. A read still out for the last view is dropped.
	$effect(() => {
		void data.first;
		untrack(() => {
			generation += 1;
			latest += 1;
			pending = false;
			applied = '';
			// With a search or an order to keep, nothing shows until it is read again for this view
			// (an error leaves it empty, never another listing).
			const again = !!term || sort !== 'joined';
			shown = again ? { users: [], next_after: null } : null;
			if (again) void search(term);
		});
	});

	// The bar's search reads as typed, a moment after typing stops.
	let query = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;
	$effect(() => {
		const text = query.trim();
		clearTimeout(timer);
		if (text === term) return;
		timer = setTimeout(() => void search(text), 250);
		return () => clearTimeout(timer);
	});

	const VIEWS = [
		{ id: 'current', label: 'Current', href: resolve('/admin/users') },
		{ id: 'deleted', label: 'Deleted', href: `${resolve('/admin/users')}?view=deleted` }
	];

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
		{ id: 'name', label: 'Name', minWidth: 160, cell: nameCell },
		{ id: 'email', label: 'Email', from: 480, format: (u) => u.email ?? '' },
		{
			id: 'status',
			label: 'Status',
			width: 110,
			value: (u) => u.status,
			hideSame: true,
			cell: statusCell
		},
		{ id: 'roles', label: 'Service role', from: 480, width: 140, cell: rolesCell },
		{
			id: 'signed-in',
			label: 'Last sign-in',
			from: 672,
			align: 'end',
			format: (u) => (u.last_sign_in_at ? day(u.last_sign_in_at) : 'Never')
		},
		{ id: 'joined', label: 'Joined', from: 896, align: 'end', format: (u) => day(u.created_at) }
	];
</script>

{#snippet nameCell(u: DirectoryUser)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{nameOf(u)}</span>
{/snippet}

{#snippet statusCell(u: DirectoryUser)}
	<!-- Only what needs a look is marked: a disabled account. -->
	{#if u.status === 'disabled'}
		<StateMark state="failed" label="Disabled" />
	{:else}
		<span class="text-muted-foreground">{title(u.status)}</span>
	{/if}
{/snippet}

{#snippet rolesCell(u: DirectoryUser)}
	{#if u.platform_roles.includes('platform_admin')}
		<span class={u.status === 'active' ? undefined : 'text-muted-foreground'}>Platform admin</span>
	{/if}
{/snippet}

<Page title="Users" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]} flush>
	{#snippet toolbar()}
		<ViewBar
			views={VIEWS}
			{view}
			count={listing && !listing.next_after && !pending && !error
				? `${listing.users.length} ${listing.users.length === 1 ? 'person' : 'people'}`
				: undefined}
			searchLabel="Search people…"
			bind:search={query}
		>
			{#snippet display()}
				<div class="flex items-center justify-between gap-3">
					<span class="text-body text-muted-foreground">Ordering</span>
					<Segmented
						size="sm"
						label="Sort users by"
						value={sort}
						onchange={order}
						options={[
							{ value: 'joined', label: 'Joined' },
							{ value: 'last_sign_in', label: 'Last sign-in' }
						]}
					/>
				</div>
			{/snippet}
		</ViewBar>
	{/snippet}
	{#if listing}
		<Table
			label={(view === 'deleted' ? 'Deleted users' : 'Users') +
				(applied ? ` matching ${applied}` : '')}
			{columns}
			rows={listing.users}
			key={(u) => u.id}
			href={(u) => resolve('/admin/users/[id]', { id: u.id })}
			rowLabel={nameOf}
		>
			{#snippet empty()}
				<!-- While a read is out, no verdict on who exists. -->
				<EmptyState
					title={pending
						? 'Reading…'
						: error
							? 'Not read'
							: applied
								? `Nobody matches “${applied}”`
								: view === 'deleted'
									? 'No user has been deleted'
									: 'Nobody has signed in yet'}
					compact
				/>
			{/snippet}
		</Table>
		<div class="flex items-center gap-3 pt-3">
			{#if listing.next_after}
				<Button size="sm" {pending} onclick={more}>Load more</Button>
			{/if}
			<FormError {error} />
		</div>
	{/if}
</Page>
