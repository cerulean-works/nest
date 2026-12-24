<script lang="ts">
	import { Button, hint, Input, Label, Section } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, type Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import {
		ceilingOf,
		count,
		effective,
		formatLimit,
		isWalltime,
		LIMITS,
		parseLimit,
		projectLimit,
		SOURCES,
		typedOf,
		usageOf
	} from '#lib/limits.ts';
	import { when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf } from '#lib/projects.ts';
	import type { LimitName, ProjectLimits } from '#lib/types.ts';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const view = $derived(data.limits.ok ? data.limits.value : null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);

	/** "All Platforms", then each Platform the Project may use (or has limits on). */
	const scopes = $derived(
		view
			? [
					{ id: null as string | null, name: m.limits_all_platforms(), granted: true },
					...view.platforms.map((p) => ({ id: p.id, name: p.display_name, granted: p.granted }))
				]
			: []
	);

	type Row = { name: LimitName; label: string; gloss: string; perJob: boolean };
	interface Scope {
		id: string | null;
		name: string;
		granted: boolean;
	}
	interface Cells {
		value: Snippet<[Row]>;
		applies: Snippet<[Row]>;
		use: Snippet<[Row]>;
		changed: Snippet<[Row]>;
		actions: Snippet<[Row]>;
	}
	/** One scope's table; its cells are snippets that know the scope. */
	const columnsFor = (v: ProjectLimits, scope: Scope, cells: Cells): Column<Row>[] => [
		{ id: 'limit', label: m.limits_col_limit(), minWidth: 130, cell: limitCell },
		{ id: 'value', label: m.limits_col_project_limit(), minWidth: 100, cell: cells.value },
		{
			id: 'applies',
			label: m.limits_col_applies(),
			from: 'sm',
			minWidth: 210,
			cell: cells.applies
		},
		{
			id: 'ceiling',
			label: m.limits_source_ceiling(),
			from: 'md',
			width: 110,
			format: (r) => {
				if (!scope.id) return '';
				const c = ceilingOf(v.ceilings, scope.id, r.name);
				return c ? formatLimit(r.name, c.value) : m.common_none();
			}
		},
		{ id: 'use', label: m.limits_col_in_use(), align: 'end', from: 'sm', cell: cells.use },
		{
			id: 'changed',
			label: m.limits_col_last_changed(),
			from: 'lg',
			minWidth: 190,
			cell: cells.changed
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 110, cell: cells.actions }
	];

	// ---- Editing ---------------------------------------------------------------------------

	interface Editing {
		platform: string | null;
		scope: string;
		name: LimitName;
		version: number;
		ceiling: number | null;
	}
	let editing = $state<Editing | null>(null);
	let editOpen = $state(false);
	let clearOpen = $state(false);
	let typed = $state('');

	function open(v: ProjectLimits, platform: string | null, scope: string, name: LimitName) {
		const current = projectLimit(v, platform, name);
		editing = {
			platform,
			scope,
			name,
			version: current?.version ?? 0,
			// Only a Platform's own value is refused above its ceiling; a Project-wide value is
			// kept, and the ceiling still applies on that Platform.
			ceiling: platform ? (ceilingOf(v.ceilings, platform, name)?.value ?? null) : null
		};
		typed = typedOf(name, current?.value);
		return current;
	}

	const typedCheck = $derived(
		editing && view
			? parseLimit(editing.name, typed, view.max_values[editing.name], editing.ceiling)
			: null
	);

	/** A stale version reads the page again, so the dialog's next try starts from what's stored. */
	async function send(path: string, body: Record<string, unknown>, done: string) {
		try {
			await change(() => post(path, body), done);
		} catch (failure) {
			const cause = (failure as Error).cause;
			if (cause instanceof ApiError && cause.status === 409) {
				await invalidateAll();
				if (editing && view) {
					const now = projectLimit(view, editing.platform, editing.name);
					editing.version = now?.version ?? 0;
				}
			}
			throw failure;
		}
	}

	async function save() {
		if (!editing || !typedCheck) return;
		if ('error' in typedCheck) throw new Error(typedCheck.error);
		const { name, platform, version, scope } = editing;
		await send(
			`/api/projects/${q(data.id)}/limits`,
			{ platform, limit: name, value: typedCheck.value, expected_version: version },
			m.limits_set_done({
				limit: LIMITS.find((l) => l.name === name)?.label ?? name,
				scope,
				value: formatLimit(name, typedCheck.value)
			})
		);
	}

	async function clear() {
		if (!editing) return;
		const { name, platform, version, scope } = editing;
		await send(
			`/api/projects/${q(data.id)}/limits/clear`,
			{ platform, limit: name, expected_version: version },
			m.limits_cleared_done({
				limit: (LIMITS.find((l) => l.name === name)?.label ?? name).toLowerCase(),
				scope
			})
		);
	}

	const editingLabel = $derived(
		editing ? (LIMITS.find((l) => l.name === editing!.name)?.label ?? '') : ''
	);
</script>

{#snippet limitCell(r: Row)}
	<span class="min-w-0 truncate" {@attach hint(r.gloss)}>{r.label}</span>
{/snippet}

{#if !data.limits.ok || !view}
	<Unavailable
		why={data.limits.ok ? 'missing' : data.limits.why}
		title={m.nav_usage_limits()}
		{breadcrumbs}
	/>
{:else}
	<Page title={m.nav_usage_limits()} {breadcrumbs}>
		<div class="grid max-w-2xl gap-2 text-body text-muted-foreground">
			<p>{m.limits_intro_project()}</p>
			<p>{m.limits_intro_slurm()}</p>
		</div>

		{#if view.admission_policy === 'slurm'}
			<Notice class="mt-4 max-w-2xl">{m.limits_slurm_policy()}</Notice>
		{/if}
		{#if !view.can_edit}
			<Notice class="mt-4 max-w-2xl">
				{view.role ? m.limits_read_only_as({ role: roleLabel(view.role) }) : m.limits_read_only()}
			</Notice>
		{/if}

		{#each scopes as scope (scope.id ?? 'all')}
			{@const usage = scope.id ? view.usage.platforms[scope.id] : view.usage.total}

			{#snippet value(r: Row)}
				{@const own = projectLimit(view, scope.id, r.name)}
				{#if own}
					<span class="flex min-w-0 gap-1.5">
						<span>{formatLimit(r.name, own.value)}</span>
						{#if own.locked}
							<span class="min-w-0 truncate text-muted-foreground" data-cell-hint
								>{m.limits_set_by_admin()}</span
							>
						{/if}
					</span>
				{:else}
					<span class="text-muted-foreground">{m.limits_not_set()}</span>
				{/if}
			{/snippet}

			{#snippet applies(r: Row)}
				{@const applied = effective(view, scope.id, r.name)}
				{#if applied}
					<span class="flex min-w-0 gap-1.5">
						<span>{formatLimit(r.name, applied.value)}</span>
						<span class="min-w-0 truncate text-muted-foreground" data-cell-hint
							>{SOURCES[applied.source]()}</span
						>
					</span>
				{:else}
					<span class="min-w-0 truncate text-muted-foreground" data-cell-hint
						>{m.limits_slurm_decides()}</span
					>
				{/if}
			{/snippet}

			{#snippet use(r: Row)}
				{@const used = usageOf(r.name, usage)}
				{@const applied = effective(view, scope.id, r.name)}
				{#if used !== null}
					{count(used)}{#if applied}<span class="whitespace-pre text-muted-foreground"
							>{` / ${count(applied.value)}`}</span
						>{/if}
				{/if}
			{/snippet}

			{#snippet changed(r: Row)}
				{@const own = projectLimit(view, scope.id, r.name)}
				{#if own}
					<span class="min-w-0 truncate" data-cell-hint>
						{when(own.updated_at)}
						<span class="text-muted-foreground">
							{m.limits_changed_by({
								name: own.updated_by?.display_name ?? m.limits_someone_outside()
							})}
						</span>
					</span>
				{/if}
			{/snippet}

			{#snippet actions(r: Row)}
				{@const own = projectLimit(view, scope.id, r.name)}
				{#if view.can_edit && own?.locked}
					<!-- A platform administrator's override: only they may change or clear it. -->
					<span class="sr-only">{m.limits_read_only_locked()}</span>
				{:else if view.can_edit}
					<Button
						variant="ghost"
						size="xs"
						aria-label={m.limits_set_aria({ limit: r.label.toLowerCase(), scope: scope.name })}
						onclick={() => {
							open(view, scope.id, scope.name, r.name);
							editOpen = true;
						}}>{own ? m.limits_change() : m.limits_set()}</Button
					>
					{#if own}
						<Button
							variant="ghost"
							size="xs"
							aria-label={m.limits_clear_aria({ limit: r.label.toLowerCase(), scope: scope.name })}
							onclick={() => {
								open(view, scope.id, scope.name, r.name);
								clearOpen = true;
							}}>{m.common_clear()}</Button
						>
					{/if}
				{/if}
			{/snippet}

			<Section title={scope.name} id={`limits-${scope.id ?? 'all'}`}>
				{#if !scope.granted}
					<p class="mb-2 text-body text-muted-foreground">{m.limits_not_granted()}</p>
				{/if}
				<Table
					label={m.limits_table_label({ scope: scope.name })}
					columns={columnsFor(view, scope, { value, applies, use, changed, actions })}
					rows={LIMITS}
					key={(r) => r.name}
				/>
			</Section>
		{/each}
	</Page>

	{#if editing}
		<ActionDialog
			bind:open={editOpen}
			title={m.limits_edit_title({ limit: editingLabel, scope: editing.scope })}
			description={m.limits_edit_description()}
			submit={m.limits_save()}
			run={save}
			ready={!!typedCheck && !('error' in typedCheck)}
		>
			<div class="grid gap-1.5">
				<Label for="limit-value"
					>{isWalltime(editing.name)
						? m.limits_label_minutes({ label: editingLabel })
						: editingLabel}</Label
				>
				<Input
					id="limit-value"
					inputmode="numeric"
					bind:value={typed}
					autocomplete="off"
					aria-describedby="limit-help"
				/>
				<p id="limit-help" class="text-small text-muted-foreground">
					{#if typed && typedCheck && 'error' in typedCheck}
						{typedCheck.error}
					{:else if editing.ceiling !== null}
						{m.limits_at_most_ceiling({ value: formatLimit(editing.name, editing.ceiling) })}
					{:else}
						{m.limits_whole_hint()}
					{/if}
				</p>
			</div>
		</ActionDialog>
		<ActionDialog
			bind:open={clearOpen}
			title={m.limits_clear_title({ limit: editingLabel.toLowerCase(), scope: editing.scope })}
			description={m.limits_clear_description()}
			submit={m.limits_clear()}
			run={clear}
			danger
		/>
	{/if}
{/if}
