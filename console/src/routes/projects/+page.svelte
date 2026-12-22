<script lang="ts">
	import { Button, EmptyState, Icon, Input, Select, StateMark } from '@cerulean-works/ui';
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
	const ROLES = [
		{ value: '', label: 'All roles' },
		...['owner', 'admin', 'member', 'viewer'].map((r) => ({ value: r, label: title(r) }))
	];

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
		{ id: 'status', label: 'On this controller', from: 'sm', cell: statusCell },
		{ id: 'created', label: 'Created', from: 'md', align: 'end', format: (p) => day(p.created_at) }
	];
</script>

{#snippet nameCell(p: Project)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{labelOf(p, list)}</span>
{/snippet}

{#snippet statusCell(p: Project)}
	{@const s = status(eligibility(data.connect, p.id))}
	<StateMark state={s.state} label={s.text} />
{/snippet}

{#snippet filters()}
	<div class="relative w-56" role="search">
		<Icon
			name="search"
			size="sm"
			class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
		/>
		<Input
			type="search"
			aria-label="Search projects"
			autocomplete="off"
			placeholder="Search"
			class="h-7 pl-8"
			bind:value={search}
		/>
	</div>
	<Select.Root type="single" bind:value={role} items={ROLES}>
		<!-- "All roles" has no value, which the Select shows as its placeholder. -->
		<Select.Trigger aria-label="Role" variant="quiet" size="bar" placeholder="All roles" />
		<Select.Content>
			{#each ROLES as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
		</Select.Content>
	</Select.Root>
	{#if shown.length < list.length}
		<span class="ml-auto text-small text-muted-foreground" aria-live="polite">
			{shown.length} of {list.length}
		</span>
	{/if}
{/snippet}

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Projects" toolbar={list.length ? filters : undefined}>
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
				{#snippet empty()}<EmptyState title="No project matches" class="py-4" />{/snippet}
			</Table>
		{/if}
	</Page>
{/if}
