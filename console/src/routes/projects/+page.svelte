<script lang="ts">
	import {
		Button,
		DataTable,
		EmptyState,
		Icon,
		Input,
		Label,
		listKeys,
		Select,
		StateMark,
		type DataTableColumn
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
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

	const columns: DataTableColumn<Project>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Your role', width: 110, format: (p) => title(p.role) },
		{ id: 'status', label: 'On this Controller', cell: statusCell },
		{ id: 'created', label: 'Created', align: 'end', format: (p) => day(p.created_at) }
	];
</script>

{#snippet nameCell(p: Project)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{labelOf(p, list)}</span>
{/snippet}

{#snippet statusCell(p: Project)}
	{@const s = status(eligibility(data.connect, p.id))}
	<StateMark state={s.state} label={s.text} />
{/snippet}

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Projects">
		{#snippet actions()}
			<!-- Platform administrators only, as the server allows. -->
			{#if shell.admin}
				<Button variant="primary" size="bar" icon="plus" href={resolve('/projects/new')}>
					New project
				</Button>
			{/if}
		{/snippet}
		{#if !list.length}
			<EmptyState
				icon="folder"
				title="You aren’t in any Project yet"
				description={shell.admin
					? 'As a platform administrator, you can create one and choose its Owner. Projects you create for someone else are listed under Platform, not here.'
					: 'Ask a platform administrator to create one for you, or a Project’s Owner to invite you. Then accept the invitation under Invitations.'}
			>
				{#snippet actions()}
					{#if shell.admin}
						<Button variant="primary" icon="plus" href={resolve('/projects/new')}>
							New project
						</Button>
					{:else}
						<Button variant="link" href={resolve('/invitations')}>Go to Invitations</Button>
					{/if}
				{/snippet}
			</EmptyState>
		{:else}
			<div class="mb-2 flex flex-wrap items-end gap-3" role="search">
				<div class="grid min-w-56 flex-1 gap-1.5">
					<Label for="project-search">Search projects</Label>
					<div class="relative">
						<Icon
							name="search"
							size="sm"
							class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
						/>
						<Input
							id="project-search"
							type="search"
							autocomplete="off"
							placeholder="Name, e.g. climate-lab"
							class="pl-8"
							bind:value={search}
						/>
					</div>
				</div>
				<div class="grid w-40 gap-1.5">
					<Label for="project-role">Role</Label>
					<Select.Root type="single" bind:value={role} items={ROLES}>
						<!-- "All roles" has no value, which the Select shows as its placeholder. -->
						<Select.Trigger id="project-role" class="w-full" placeholder="All roles" />
						<Select.Content>
							{#each ROLES as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
						</Select.Content>
					</Select.Root>
				</div>
			</div>
			<DataTable
				label="Projects you’re a member of"
				{columns}
				rows={shown}
				key={(p) => p.id}
				href={(p) => resolve('/projects/[id]', { id: p.id })}
				rowLabel={(p) => labelOf(p, list)}
				{@attach listKeys()}
			>
				{#snippet empty()}<EmptyState title="No Project matches" class="py-4" />{/snippet}
			</DataTable>
			<p class="pt-3 text-small text-muted-foreground" aria-live="polite">
				{shown.length} of {list.length} shown
			</p>
		{/if}
	</Page>
{/if}
