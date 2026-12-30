<script lang="ts">
	import { Button, EmptyState, FormError, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { statusOf, nameOf } from '#lib/components/admin/admin.ts';
	import { AdminListing } from '#lib/components/admin/listing.svelte.ts';
	import SearchBox from '#lib/components/admin/SearchBox.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { AdminProject } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const listing = new AdminListing(
		'/api/admin/projects',
		(answer: NonNullable<PageProps['data']['first']>) => answer.projects,
		() => data.first,
		{ q: '' }
	);
	const list = $derived(listing.list);

	/** Names (ignoring case) that more than one listed Project has. */
	const twins = $derived(
		(() => {
			const names = (list?.rows ?? []).map((p) => p.name.toLowerCase());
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
	{#if list}
		<div class="mb-2">
			<SearchBox
				id="project-search"
				label={m.admin_projects_find()}
				placeholder={m.admin_projects_placeholder()}
				onsearch={(text) => listing.search({ q: text })}
			/>
		</div>
		<Table
			label={list.asked.q
				? m.admin_projects_matching({ term: list.asked.q })
				: m.nav_all_projects()}
			{columns}
			rows={list.rows}
			key={(p) => p.id}
			href={(p) => resolve('/admin/projects/[id]', { id: p.id })}
			rowLabel={(p) => p.name}
		>
			{#snippet empty()}
				{#if list.asked.q}
					<EmptyState title={m.admin_projects_no_match({ term: list.asked.q })} class="py-4" />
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
			{#if list.next}
				<Button size="sm" pending={listing.pending} onclick={() => listing.more()}
					>{m.common_load_more()}</Button
				>
			{/if}
			<FormError error={listing.error} />
		</div>
	{/if}
</Page>
