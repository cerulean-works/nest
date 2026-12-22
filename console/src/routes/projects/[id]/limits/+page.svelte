<script lang="ts">
	import { Button, hint, Input, Label, Section, ConfirmDialog, Notice } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import {
		ceilingOf,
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
	import { title, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { LimitName, ProjectLimits } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const view = $derived(data.limits.ok ? data.limits.value : null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);

	/** "All platforms", then each platform the Project may use (or has limits on). */
	const scopes = $derived(
		view
			? [
					{ id: null as string | null, name: 'All platforms', granted: true },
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
		{ id: 'limit', label: 'Limit', minWidth: 130, cell: limitCell },
		{ id: 'value', label: 'Project’s limit', minWidth: 100, cell: cells.value },
		{
			id: 'applies',
			label: 'Applies',
			from: 480,
			minWidth: 210,
			// Shown once any limit applies here: a column of None says nothing.
			hideSame: true,
			sortable: false,
			value: (r) => effective(v, scope.id, r.name)?.value ?? -1,
			cell: cells.applies
		},
		// All platforms have no one ceiling: the column is a platform's only.
		...(scope.id
			? [
					{
						id: 'ceiling',
						label: 'Platform ceiling',
						from: 672,
						width: 110,
						// Shown while any row has one: a column of None says nothing.
						hideSame: true,
						sortable: false,
						value: (r: Row) => ceilingOf(v.ceilings, scope.id!, r.name)?.value ?? -1,
						format: (r: Row) => {
							const c = ceilingOf(v.ceilings, scope.id!, r.name);
							return c ? formatLimit(r.name, c.value) : 'None';
						}
					}
				]
			: []),
		{ id: 'use', label: 'In use', align: 'end', from: 480, cell: cells.use },
		{
			id: 'changed',
			label: 'Last changed',
			from: 896,
			minWidth: 190,
			// Shown once a value has been set here: until then it is empty on every row.
			hideSame: true,
			sortable: false,
			value: (r) => projectLimit(v, scope.id, r.name)?.updated_at ?? '',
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
			`${LIMITS.find((l) => l.name === name)?.label} on ${scope} set to ${formatLimit(name, typedCheck.value)}.`
		);
	}

	async function clear() {
		if (!editing) return;
		const { name, platform, version, scope } = editing;
		await send(
			`/api/projects/${q(data.id)}/limits/clear`,
			{ platform, limit: name, expected_version: version },
			`The project’s ${LIMITS.find((l) => l.name === name)?.label.toLowerCase()} limit on ${scope} was cleared.`
		);
	}

	/** The page's one line says what limits do; how they combine is its hint. */
	const ABOUT =
		'Each is the smallest of the project’s own value, the platform’s ceiling and this Nest’s own setting. Slurm’s QoS and account limits still apply. Lowering a limit never stops queued or running work.';

	const editingLabel = $derived(
		editing ? (LIMITS.find((l) => l.name === editing!.name)?.label ?? '') : ''
	);
</script>

{#snippet limitCell(r: Row)}
	<span class="min-w-0 truncate" {@attach hint(r.gloss)}>{r.label}</span>
{/snippet}

{#if !data.limits.ok || !view}
	<Unavailable why={data.limits.ok ? 'missing' : data.limits.why} title="Limits" {breadcrumbs} />
{:else}
	<Page title="Limits" {breadcrumbs}>
		<p class="max-w-2xl text-body text-muted-foreground">
			<span {@attach hint(ABOUT)}>Nest refuses new work that would go over these limits.</span>
		</p>

		{#if view.admission_policy === 'slurm'}
			<Notice class="mt-4 max-w-2xl">
				This Nest leaves its own compute quotas to Slurm. The limits set here and platform ceilings
				still apply.
			</Notice>
		{/if}
		{#if !view.can_edit}
			<Notice class="mt-4 max-w-2xl">
				You can see these limits{view.role ? ` as ${title(view.role)}` : ''}. Only the project’s
				Owner and Admins can change them.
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
								>Set by a platform administrator</span
							>
						{/if}
					</span>
				{:else}
					<span class="text-muted-foreground">None</span>
				{/if}
			{/snippet}

			{#snippet applies(r: Row)}
				{@const applied = effective(view, scope.id, r.name)}
				{#if applied}
					<span class="flex min-w-0 gap-1.5">
						<span>{formatLimit(r.name, applied.value)}</span>
						<span class="min-w-0 truncate text-muted-foreground" data-cell-hint
							>{SOURCES[applied.source]}</span
						>
					</span>
				{:else}
					<span class="text-muted-foreground" {@attach hint('No Nest limit: Slurm decides')}
						>None</span
					>
				{/if}
			{/snippet}

			{#snippet use(r: Row)}
				{@const used = usageOf(r.name, usage)}
				{@const applied = effective(view, scope.id, r.name)}
				{#if used !== null}
					{used.toLocaleString()}{#if applied}<span class="whitespace-pre text-muted-foreground"
							>{` / ${applied.value.toLocaleString()}`}</span
						>{/if}
				{/if}
			{/snippet}

			{#snippet changed(r: Row)}
				{@const own = projectLimit(view, scope.id, r.name)}
				{#if own}
					<span class="min-w-0 truncate" data-cell-hint>
						{when(own.updated_at)}
						<span class="text-muted-foreground">
							by {own.updated_by?.display_name ?? 'someone outside the project'}
						</span>
					</span>
				{/if}
			{/snippet}

			{#snippet actions(r: Row)}
				{@const own = projectLimit(view, scope.id, r.name)}
				<!-- Shown on the row's hover or focus, always on touch, as every row's actions. -->
				<span
					class="flex items-center gap-1 opacity-0 group-hover/row:opacity-100 focus-within:opacity-100 pointer-coarse:opacity-100"
				>
					{#if view.can_edit && own?.locked}
						<!-- A platform administrator's override: only they may change or clear it. -->
						<span class="sr-only">Read-only: set by a platform administrator</span>
					{:else if view.can_edit}
						<Button
							variant="ghost"
							size="xs"
							aria-label={`Set ${r.label.toLowerCase()} on ${scope.name}`}
							onclick={() => {
								open(view, scope.id, scope.name, r.name);
								editOpen = true;
							}}>{own ? 'Change' : 'Set'}</Button
						>
						{#if own}
							<Button
								variant="ghost"
								size="xs"
								aria-label={`Clear ${r.label.toLowerCase()} on ${scope.name}`}
								onclick={() => {
									open(view, scope.id, scope.name, r.name);
									clearOpen = true;
								}}>Clear</Button
							>
						{/if}
					{/if}
				</span>
			{/snippet}

			<Section title={scope.name} id={`limits-${scope.id ?? 'all'}`}>
				{#if !scope.granted}
					<p class="mb-2 text-body text-muted-foreground">
						No longer granted to this project; its limits stay until cleared.
					</p>
				{/if}
				<Table
					label={`Limits: ${scope.name}`}
					columns={columnsFor(view, scope, { value, applies, use, changed, actions })}
					rows={LIMITS}
					key={(r) => r.name}
				/>
			</Section>
		{/each}
	</Page>

	{#if editing}
		<ConfirmDialog
			size="lg"
			bind:open={editOpen}
			title={`${editingLabel} on ${editing.scope}`}
			description="New work over the limit is refused. Work already queued or running keeps going."
			confirmLabel="Save limit"
			onconfirm={save}
			ready={!!typedCheck && !('error' in typedCheck)}
		>
			<div class="grid gap-1.5">
				<Label for="limit-value">{editingLabel}{isWalltime(editing.name) ? ' (minutes)' : ''}</Label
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
						At most {formatLimit(editing.name, editing.ceiling)}, this platform’s ceiling.
					{:else}
						A whole number, 1 or more.
					{/if}
				</p>
			</div>
		</ConfirmDialog>
		<ConfirmDialog
			bind:open={clearOpen}
			title={`Clear ${editingLabel.toLowerCase()} on ${editing.scope}?`}
			description="The project sets no value of its own here any more. A platform ceiling or this Nest’s own limit may still apply."
			confirmLabel="Clear limit"
			onconfirm={clear}
			danger
		/>
	{/if}
{/if}
