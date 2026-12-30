<script lang="ts">
	import { Button, EmptyState, FormError, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { nameOf, userStatusLabel } from '#lib/components/admin/admin.ts';
	import { AdminListing } from '#lib/components/admin/listing.svelte.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { DirectoryUser } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	// `deleted`: 'true' lists deleted users only, as history; they're hidden everywhere else.
	// `sort`: 'last_sign_in' is latest sign-in first, those who never signed in last (server-side);
	// empty is by the day they joined.
	const listing = new AdminListing(
		'/api/admin/users',
		(answer: NonNullable<PageProps['data']['first']>) => answer.users,
		() => data.first,
		{ deleted: '', sort: '', q: '' }
	);
	const list = $derived(listing.list);

	/** The view and the order that the buttons show: after a failed change, the list's own again. */
	const chosen = $derived(listing.chosen);
	/** The search as typed, also after it failed. */
	let term = '';

	/** Reads the list as chosen now, with `change`. */
	function read(change: { deleted?: '' | 'true'; sort?: '' | 'last_sign_in' } = {}) {
		if (chosen) void listing.search({ ...chosen, ...change, q: term });
	}

	function search(text: string) {
		// One letter matches nearly everyone, and the server asks for two.
		term = text.length === 1 ? '' : text;
		read();
	}

	function show(deleted: '' | 'true') {
		if (chosen?.deleted !== deleted) read({ deleted });
	}

	function order(sort: '' | 'last_sign_in') {
		if (chosen?.sort !== sort) read({ sort });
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
	{#if list && chosen}
		<div class="mb-3 flex gap-1" role="group" aria-label={m.adminu_which_users()}>
			<Button
				size="sm"
				variant={chosen.deleted ? 'ghost' : 'secondary'}
				aria-pressed={!chosen.deleted}
				onclick={() => show('')}>{m.adminu_view_current()}</Button
			>
			<Button
				size="sm"
				variant={chosen.deleted ? 'secondary' : 'ghost'}
				aria-pressed={!!chosen.deleted}
				onclick={() => show('true')}>{m.adminu_status_deleted()}</Button
			>
			<div class="ml-auto flex gap-1" role="group" aria-label={m.adminu_sort_users_by()}>
				<Button
					size="sm"
					variant={chosen.sort ? 'ghost' : 'secondary'}
					aria-pressed={!chosen.sort}
					onclick={() => order('')}>{m.adminu_joined()}</Button
				>
				<Button
					size="sm"
					variant={chosen.sort ? 'secondary' : 'ghost'}
					aria-pressed={!!chosen.sort}
					onclick={() => order('last_sign_in')}>{m.adminu_last_sign_in()}</Button
				>
			</div>
		</div>
		{#if list.asked.deleted}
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
			label={list.asked.deleted
				? list.asked.q
					? m.adminu_table_deleted_matching({ term: list.asked.q })
					: m.adminu_table_deleted()
				: list.asked.q
					? m.adminu_table_users_matching({ term: list.asked.q })
					: m.nav_users()}
			{columns}
			rows={list.rows}
			key={(u) => u.id}
			href={(u) => resolve('/admin/users/[id]', { id: u.id })}
			rowLabel={nameOf}
		>
			{#snippet empty()}
				<EmptyState
					title={list.asked.q
						? m.adminu_nobody_matches({ term: list.asked.q })
						: list.asked.deleted
							? m.adminu_none_deleted()
							: m.adminu_nobody_signed_in()}
					class="py-4"
				/>
			{/snippet}
		</Table>
		<div class="flex items-center gap-3 pt-3">
			{#if list.next}
				<Button size="sm" pending={listing.pending} onclick={() => listing.more()}
					>{m.adminu_load_more()}</Button
				>
			{/if}
			<FormError error={listing.error} />
		</div>
	{/if}
</Page>
