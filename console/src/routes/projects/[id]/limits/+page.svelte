<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, type Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Section from '#lib/components/Section.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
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
	const trail = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);

	/** "All Platforms", then each Platform the Project may use (or has limits on). */
	const scopes = $derived(
		view
			? [
					{ id: null as string | null, name: 'All Platforms', granted: true },
					...view.platforms.map((p) => ({ id: p.id, name: p.display_name, granted: p.granted }))
				]
			: []
	);

	type Row = { name: LimitName; label: string; gloss: string; perJob: boolean };
	const COLUMNS: Column[] = [
		{ id: 'limit', label: 'Limit', fill: true },
		{ id: 'value', label: 'Project’s limit' },
		{ id: 'applies', label: 'Applies', from: 'sm' },
		{ id: 'ceiling', label: 'Platform ceiling', from: 'md' },
		{ id: 'use', label: 'In use', align: 'end', from: 'sm' },
		{ id: 'changed', label: 'Last changed', from: 'lg' },
		{ id: 'actions', label: 'Actions', quiet: true }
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
			`The Project’s ${LIMITS.find((l) => l.name === name)?.label.toLowerCase()} limit on ${scope} was cleared.`
		);
	}

	const editingLabel = $derived(
		editing ? (LIMITS.find((l) => l.name === editing!.name)?.label ?? '') : ''
	);
</script>

{#if !data.limits.ok || !view}
	<Unavailable why={data.limits.ok ? 'missing' : data.limits.why} title="Usage limits" {trail} />
{:else}
	<Page title="Usage limits" {trail}>
		<div class="mb-6 grid max-w-[44rem] gap-2 text-[13px] text-muted-foreground">
			<p>
				Nest refuses new work that would go over these limits. Each one is the smallest of the
				Project’s own value, the Platform’s ceiling (set by a platform administrator) and this
				Nest’s own setting.
			</p>
			<p>
				Slurm’s own QoS and account limits still apply on each Platform, and a shared Slurm account
				may run out before any limit here is reached. Lowering a limit never stops work that is
				already queued or running: it only refuses new work.
			</p>
		</div>

		{#if view.admission_policy === 'slurm'}
			<div class="mb-6 max-w-[44rem]">
				<Callout
					>This Nest leaves its own compute quotas to Slurm. The limits set here and Platform
					ceilings still apply.</Callout
				>
			</div>
		{/if}
		{#if !view.can_edit}
			<div class="mb-6 max-w-[44rem]">
				<Callout
					>You can see these limits{view.role ? ` as ${title(view.role)}` : ''}. Only the Project’s
					Owner and Admins can change them.</Callout
				>
			</div>
		{/if}

		{#each scopes as scope (scope.id ?? 'all')}
			{@const usage = scope.id ? view.usage.platforms[scope.id] : view.usage.total}
			<Section
				title={scope.name}
				id={`limits-${scope.id ?? 'all'}`}
				lead={scope.id === null
					? 'On every Platform. Counts cover all of the Project’s work.'
					: scope.granted
						? 'On this Platform only. Counts cover the Project’s work here.'
						: 'No longer granted to this Project; its limits stay until cleared.'}
			>
				<DataTable
					label={`Usage limits: ${scope.name}`}
					columns={COLUMNS}
					rows={LIMITS as Row[]}
					key={(r: Row) => r.name}
				>
					{#snippet cell(r: Row, col: string)}
						{@const own = projectLimit(view, scope.id, r.name)}
						{@const applied = effective(view, scope.id, r.name)}
						{#if col === 'limit'}
							<span>{r.label}</span>
							<span class="block text-xs text-muted-foreground">{r.gloss}</span>
						{:else if col === 'value'}
							{#if own}
								{formatLimit(r.name, own.value)}
								{#if own.locked}
									<span class="block text-xs text-muted-foreground"
										>Set by a platform administrator</span
									>
								{/if}
							{:else}
								<span class="text-muted-foreground">Not set</span>
							{/if}
						{:else if col === 'applies'}
							{#if applied}
								{formatLimit(r.name, applied.value)}
								<span class="block text-xs text-muted-foreground">{SOURCES[applied.source]}</span>
							{:else}
								<span class="text-muted-foreground">No Nest limit — Slurm decides</span>
							{/if}
						{:else if col === 'ceiling'}
							{@const c = scope.id ? ceilingOf(view.ceilings, scope.id, r.name) : null}
							{#if c}
								{formatLimit(r.name, c.value)}
							{:else}
								<span class="text-muted-foreground">{scope.id ? 'None' : '—'}</span>
							{/if}
						{:else if col === 'use'}
							{@const used = usageOf(r.name, usage)}
							{#if used === null}
								<span class="text-muted-foreground">—</span>
							{:else}
								{used.toLocaleString()}{#if applied}<span class="text-muted-foreground">
										/ {applied.value.toLocaleString()}</span
									>{/if}
							{/if}
						{:else if col === 'changed'}
							{#if own}
								{when(own.updated_at)}
								<span class="block text-xs text-muted-foreground"
									>by {own.updated_by?.display_name ?? 'someone outside the Project'}</span
								>
							{:else}
								<span class="text-muted-foreground">—</span>
							{/if}
						{:else if view.can_edit && own?.locked}
							<!-- A platform administrator's override: only they may change or clear it. -->
							<span class="sr-only">Read-only: set by a platform administrator</span>
						{:else if view.can_edit}
							<div class="flex justify-end gap-1">
								<Button
									variant="ghost"
									size="sm"
									class="relative z-10"
									aria-label={`Set ${r.label.toLowerCase()} on ${scope.name}`}
									onclick={() => {
										open(view, scope.id, scope.name, r.name);
										editOpen = true;
									}}>{own ? 'Change' : 'Set'}</Button
								>
								{#if own}
									<Button
										variant="ghost"
										size="sm"
										class="relative z-10"
										aria-label={`Clear ${r.label.toLowerCase()} on ${scope.name}`}
										onclick={() => {
											open(view, scope.id, scope.name, r.name);
											clearOpen = true;
										}}>Clear</Button
									>
								{/if}
							</div>
						{/if}
					{/snippet}
				</DataTable>
			</Section>
		{/each}
	</Page>

	{#if editing}
		<ActionDialog
			bind:open={editOpen}
			title={`${editingLabel} on ${editing.scope}`}
			description="New work over the limit is refused. Work already queued or running keeps going."
			submit="Save limit"
			run={save}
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
				<p id="limit-help" class="text-xs text-muted-foreground">
					{#if typed && typedCheck && 'error' in typedCheck}
						{typedCheck.error}
					{:else if editing.ceiling !== null}
						At most {formatLimit(editing.name, editing.ceiling)}, this Platform’s ceiling.
					{:else}
						A whole number, 1 or more.
					{/if}
				</p>
			</div>
		</ActionDialog>
		<ActionDialog
			bind:open={clearOpen}
			title={`Clear ${editingLabel.toLowerCase()} on ${editing.scope}?`}
			description="The Project sets no value of its own here any more. A Platform ceiling or this Nest’s own limit may still apply."
			submit="Clear limit"
			run={clear}
			danger
		/>
	{/if}
{/if}
