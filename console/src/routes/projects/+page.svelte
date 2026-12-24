<script lang="ts">
	import { Button, EmptyState, Icon, Input, Label, Select, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import type { Project, Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import { eligibility, status } from '#lib/components/project/eligibility.ts';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const list = $derived(shell.projects);

	let search = $state('');
	let role = $state('');
	const ROLES = [
		{ value: '', label: m.proj_all_roles() },
		...['owner', 'admin', 'member', 'viewer'].map((r) => ({ value: r, label: roleLabel(r) }))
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
		{ id: 'name', label: m.common_project(), minWidth: 160, cell: nameCell },
		{ id: 'role', label: m.proj_your_role(), width: 110, format: (p) => roleLabel(p.role) },
		{ id: 'status', label: m.proj_col_on_controller(), from: 'sm', cell: statusCell },
		{
			id: 'created',
			label: m.common_created(),
			from: 'md',
			align: 'end',
			format: (p) => day(p.created_at)
		}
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
	<Page title={m.nav_projects()}>
		{#snippet actions()}
			<!-- Platform administrators only, as the server allows. -->
			{#if shell.admin}
				<Button variant="primary" size="bar" icon="plus" href={resolve('/projects/new')}>
					{m.nav_new_project()}
				</Button>
			{/if}
		{/snippet}
		{#if !list.length}
			<EmptyState
				icon="folder"
				title={m.proj_empty_title()}
				description={shell.admin ? m.proj_empty_admin() : m.proj_empty_member()}
			>
				{#snippet actions()}
					{#if shell.admin}
						<Button variant="primary" icon="plus" href={resolve('/projects/new')}>
							{m.nav_new_project()}
						</Button>
					{:else}
						<Button variant="link" href={resolve('/invitations')}
							>{m.proj_go_to_invitations()}</Button
						>
					{/if}
				{/snippet}
			</EmptyState>
		{:else}
			<div class="mb-2 flex flex-wrap items-end gap-3" role="search">
				<div class="grid min-w-56 flex-1 gap-1.5">
					<Label for="project-search">{m.proj_search()}</Label>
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
							placeholder={m.proj_search_placeholder()}
							class="pl-8"
							bind:value={search}
						/>
					</div>
				</div>
				<div class="grid w-40 gap-1.5">
					<Label for="project-role">{m.common_role()}</Label>
					<Select.Root type="single" bind:value={role} items={ROLES}>
						<!-- "All roles" has no value, which the Select shows as its placeholder. -->
						<Select.Trigger id="project-role" class="w-full" placeholder={m.proj_all_roles()} />
						<Select.Content>
							{#each ROLES as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
						</Select.Content>
					</Select.Root>
				</div>
			</div>
			<Table
				label={m.proj_table_label()}
				{columns}
				rows={shown}
				key={(p) => p.id}
				href={(p) => resolve('/projects/[id]', { id: p.id })}
				rowLabel={(p) => labelOf(p, list)}
			>
				{#snippet empty()}<EmptyState title={m.proj_no_match()} class="py-4" />{/snippet}
			</Table>
			<p class="pt-3 text-small text-muted-foreground" aria-live="polite">
				{m.proj_shown({ shown: shown.length, total: list.length })}
			</p>
		{/if}
	</Page>
{/if}
