<script lang="ts">
	import {
		hint,
		Button,
		EmptyState,
		getPalette,
		StateMark,
		ViewBar,
		type Level
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, title } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const list = $derived(shell.projects);

	let search = $state('');
	let role = $state('');
	const ROLES = ['owner', 'admin', 'member', 'viewer'];

	// Role, chosen in the palette's Filter level and shown as a chip.
	const palette = getPalette();
	const roleLevel = (): Level => ({
		id: 'projects-filter-role',
		label: 'Role',
		items: () =>
			ROLES.map((r) => ({
				id: r,
				label: title(r),
				group: 'Role',
				checked: role === r,
				run: () => (role = r)
			}))
	});
	const filterLevel = (): Level => ({
		id: 'projects-filter',
		label: 'Filter',
		items: () => [{ id: 'role', label: 'Role', group: 'Filter', icon: 'user', level: roleLevel }]
	});

	const shown = $derived.by(() => {
		const term = search.trim().toLowerCase();
		return list.filter(
			(p) =>
				(!term || p.name.toLowerCase().includes(term) || p.id.startsWith(term)) &&
				(!role || p.role === role)
		);
	});

	const columns: Column<Project>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Your role', width: 110, format: (p) => title(p.role) },
		{ id: 'status', label: 'On this controller', from: 480, cell: statusCell },
		{ id: 'created', label: 'Created', from: 672, align: 'end', format: (p) => day(p.created_at) }
	];
</script>

{#snippet nameCell(p: Project)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{labelOf(p, list)}</span>
{/snippet}

{#snippet statusCell(p: Project)}
	{@const s = status(eligibility(data.connect, p.id))}
	<!-- What it still needs is a sentence: it is the hint, so the cell stays short. -->
	<span {@attach s.needs ? hint(s.needs) : undefined}>
		<StateMark state={s.state} label={s.text} />
	</span>
{/snippet}

{#snippet filters()}
	<ViewBar
		filters={role
			? [
					{
						id: 'role',
						field: 'Role',
						value: title(role),
						onedit: () => palette.show(roleLevel()),
						onremove: () => (role = '')
					}
				]
			: []}
		onfilter={() => palette.show(filterLevel())}
		count={shown.length < list.length
			? `${shown.length} of ${list.length}`
			: `${list.length} ${list.length === 1 ? 'project' : 'projects'}`}
		searchLabel="Search projects…"
		bind:search
	/>
{/snippet}

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Projects" toolbar={list.length ? filters : undefined} flush={!!list.length}>
		{#snippet actions()}
			<!-- Platform administrators only, as the server allows. -->
			{#if shell.admin}
				<Button variant="primary" size="bar" icon="plus" href={resolve('/projects/new')}>
					New project
				</Button>
			{/if}
		{/snippet}
		{#if !list.length}
			<EmptyState icon="folder" title="You aren’t in any project yet">
				{#snippet actions()}
					{#if shell.admin}
						<Button variant="primary" icon="plus" href={resolve('/projects/new')}>
							New project
						</Button>
					{:else}
						<Button variant="link" href={resolve('/invitations')}
							>Join with an invitation link</Button
						>
					{/if}
				{/snippet}
			</EmptyState>
		{:else}
			<Table
				label="Projects you’re a member of"
				{columns}
				rows={shown}
				key={(p) => p.id}
				href={(p) => resolve('/projects/[id]', { id: p.id })}
				rowLabel={(p) => labelOf(p, list)}
			>
				{#snippet empty()}<EmptyState title="No project matches" compact />{/snippet}
			</Table>
		{/if}
	</Page>
{/if}
