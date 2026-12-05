<script lang="ts">
	import PlusIcon from '@lucide/svelte/icons/plus';
	import SearchIcon from '@lucide/svelte/icons/search';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import Page from '#lib/components/Page.svelte';
	import Status from '#lib/components/Status.svelte';
	import { eligibility, status } from '#lib/components/project/eligibility.ts';
	import NativeSelect from '#lib/components/project/NativeSelect.svelte';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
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

	const COLUMNS: Column[] = [
		{ id: 'name', label: 'Project', fill: true },
		{ id: 'role', label: 'Your role' },
		{ id: 'status', label: 'On this Controller', from: 'sm' },
		{ id: 'created', label: 'Created', align: 'end', from: 'md' }
	];
</script>

{#if data.signedOut}
	<SignedOutGate />
{:else}
	<Page title="Projects">
		{#snippet actions()}
			<!-- Platform administrators only, as the server allows. -->
			{#if shell.admin}
				<Button size="sm" href={resolve('/projects/new')}><PlusIcon /> New project</Button>
			{/if}
		{/snippet}
		{#if !list.length}
			<EmptyState variant="onboarding" title="You aren’t in any Project yet">
				{#snippet lead()}
					{#if shell.admin}
						As a platform administrator, you can create one and choose its Owner. Projects you
						create for someone else are listed under Platform, not here.
					{:else}
						Ask a platform administrator to create one for you, or a Project’s Owner to invite you.
						Then accept the invitation under Invitations.
					{/if}
				{/snippet}
				{#snippet actions()}
					{#if shell.admin}
						<Button size="sm" href={resolve('/projects/new')}><PlusIcon /> New project</Button>
					{:else}
						<a href={resolve('/invitations')} class="text-link underline-offset-3 hover:underline"
							>Go to Invitations</a
						>
					{/if}
				{/snippet}
			</EmptyState>
		{:else}
			<p class="text-[13px] text-muted-foreground">
				Your role in each Project decides what you can manage. Whether it can run work here depends
				on what a platform administrator has set up.
			</p>
			<div class="mt-4 mb-2 flex flex-wrap items-end gap-3" role="search">
				<div class="grid min-w-[14rem] flex-1 gap-1.5">
					<label for="project-search" class="text-[13px] font-medium">Search projects</label>
					<div class="relative">
						<SearchIcon
							class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
							aria-hidden="true"
						/>
						<input
							id="project-search"
							type="search"
							autocomplete="off"
							placeholder="Name, e.g. climate-lab"
							bind:value={search}
							class="h-8 w-full rounded-lg border border-input bg-transparent pr-2.5 pl-8 text-sm outline-none placeholder:text-faint focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 dark:bg-input/30"
						/>
					</div>
				</div>
				<div class="grid w-40 gap-1.5">
					<label for="project-role" class="text-[13px] font-medium">Role</label>
					<NativeSelect id="project-role" bind:value={role} options={ROLES} />
				</div>
			</div>
			<DataTable
				label="Projects you’re a member of"
				columns={COLUMNS}
				rows={shown}
				key={(p: Project) => p.id}
			>
				{#snippet cell(p: Project, col: string)}
					{#if col === 'name'}
						<a href={resolve('/projects/[id]', { id: p.id })} class={[ROW_LINK, 'font-medium']}
							>{labelOf(p, list)}</a
						>
					{:else if col === 'role'}
						{title(p.role)}
					{:else if col === 'status'}
						{@const s = status(eligibility(data.connect, p.id))}
						<Status tone={s.tone}>{s.text}</Status>
					{:else}
						{day(p.created_at)}
					{/if}
				{/snippet}
				{#snippet empty()}No Project matches.{/snippet}
				{#snippet footer()}
					<p class="text-xs text-muted-foreground" aria-live="polite">
						{shown.length} of {list.length} shown
					</p>
				{/snippet}
			</DataTable>
		{/if}
	</Page>
{/if}
