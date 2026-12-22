<script lang="ts">
	import { EmptyState, hint, Section } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { short, when } from '#lib/messages.ts';
	import type { Replica, RuntimeSettingField, RuntimeSettingSection } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = $derived(data.settings);

	const SOURCES: Record<string, string> = {
		default: 'Default',
		file: 'File (nest.toml)',
		env: 'Environment',
		'env (overrides file)': 'Environment',
		database: 'Database'
	};

	const shown = (v: RuntimeSettingField['value']) => (v === null ? 'Not set' : String(v));

	/** One field, with the section it belongs to. */
	interface FieldRow {
		f: RuntimeSettingField;
		s: RuntimeSettingSection;
	}

	// One set of column stops for every table on the page, so columns line up across sections.
	const KEY_WIDTH = 260;
	const VALUE_WIDTH = 240;
	const SOURCE_WIDTH = 140;

	/** The stored column only when this Nest doesn't apply a version that loads and holds values. */
	const storedShown = (s: RuntimeSettingSection) =>
		!!s.stored && !s.applied && s.valid && s.fields.some((f) => f.stored !== null);

	const columnsFor = (section: RuntimeSettingSection): Column<FieldRow>[] => {
		const columns: Column<FieldRow>[] = [
			{ id: 'key', label: 'Setting', width: KEY_WIDTH, cell: keyCell },
			{ id: 'value', label: 'In force', width: VALUE_WIDTH, cell: valueCell }
		];
		const source = (r: FieldRow) =>
			r.f.source === 'default' ? '—' : (SOURCES[r.f.source] ?? r.f.source);
		if (!storedShown(section))
			return [
				...columns,
				{ id: 'source', label: 'Source', minWidth: SOURCE_WIDTH, format: source }
			];
		return [
			...columns,
			{ id: 'source', label: 'Source', width: SOURCE_WIDTH, format: source },
			{
				id: 'stored',
				label: `Stored v${section.stored?.version}`,
				minWidth: 160,
				cell: storedCell
			}
		];
	};

	const REPLICA_COLUMNS: Column<Replica>[] = [
		{ id: 'replica', label: 'Replica', width: KEY_WIDTH, cell: replicaCell },
		{ id: 'heartbeat', label: 'Last heartbeat', width: VALUE_WIDTH, cell: heartbeatCell },
		{ id: 'version', label: 'Nest', width: SOURCE_WIDTH, format: (r) => r.nest_version ?? '—' },
		{ id: 'drift', label: 'Differs from stored', minWidth: 160, cell: driftCell }
	];

	/** A stored version that isn't in force: version label and whether it fails to load. */
	const storedState = (s: RuntimeSettingSection) =>
		s.stored && (!s.valid || !s.applied)
			? { version: `Version ${s.stored.version}`, invalid: !s.valid }
			: null;

	/** Text split so setting keys and quoted values are set in mono, the prose not. */
	const TOKEN = /([a-z_]+\.[a-z_.]+|'[^']*'|\d[\d:-]*\d)/g;
	const parts = (text: string) => text.split(TOKEN).map((t, i) => ({ text: t, code: i % 2 === 1 }));
</script>

{#snippet keyCell({ f }: FieldRow)}
	<span class="min-w-0 truncate font-mono text-small" {@attach hint(f.env)}>{f.key}</span>
{/snippet}

{#snippet valueCell({ f }: FieldRow)}
	<span class="min-w-0 truncate whitespace-nowrap {f.value === null ? 'text-muted-foreground' : ''}"
		>{shown(f.value)}</span
	>
{/snippet}

{#snippet storedCell({ f }: FieldRow)}
	{#if f.drifted}
		<span
			class="min-w-0 truncate whitespace-nowrap text-foreground"
			{@attach hint('Differs from what’s in force')}>{shown(f.stored)}</span
		>
	{:else}
		<span class="min-w-0 truncate whitespace-nowrap text-muted-foreground">{shown(f.stored)}</span>
	{/if}
{/snippet}

{#snippet replicaCell(r: Replica)}
	<span class="min-w-0 truncate font-mono text-small">{r.replica_id.slice(0, 8)}</span>
	{#if r.this}<span class="ml-1.5 text-muted-foreground">this replica</span>{/if}
{/snippet}

{#snippet heartbeatCell(r: Replica)}
	<span class="min-w-0 truncate" {@attach hint(when(r.heartbeat_at))}>{short(r.heartbeat_at)}</span>
	{#if !r.live}<span class="ml-1.5 text-destructive">Stale</span>{/if}
{/snippet}

{#snippet driftCell(r: Replica)}
	{@const fields = r.reports.flatMap((report) => report.drifted_fields)}
	{#if !r.live}
		<span class="text-muted-foreground">Unknown</span>
	{:else if fields.length}
		<span class="min-w-0 truncate font-mono text-small">{fields.join(', ')}</span>
	{:else}
		<span class="text-muted-foreground">Nothing</span>
	{/if}
{/snippet}

<Page title="Runtime settings" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]}>
	{#if view}
		{#if view.stale}
			<Notice tone="warn" class="max-w-2xl">
				The database could not be read just now; these are the values last loaded.
			</Notice>
		{/if}
		{#if !view.sections.length && !view.database}
			<!-- A listener run without its controller (a test, a preview) has none to show. -->
			<EmptyState
				title="No settings to show"
				description="The controller reports them; this listener runs without one."
			/>
		{/if}
		{#each view.sections as section (section.section)}
			{@const state = storedState(section)}
			<Section title={section.title || section.section} id={`settings-${section.section}`}>
				{#if state?.invalid}
					<Notice tone="bad" class="mb-3 max-w-2xl">
						{state.version} doesn’t load:
						{#each section.problems as problem, i (problem)}{i
								? '; '
								: ''}{#each parts(problem) as part, j (j)}{#if part.code}<code
										class="font-mono text-small">{part.text}</code
									>{:else}{part.text}{/if}{/each}{/each}
					</Notice>
				{:else if state}
					<Notice tone="warn" class="mb-3 max-w-2xl">
						{state.version} is stored, but this Nest version can’t apply it. Deploy a version that supports
						database settings.
					</Notice>
				{/if}
				<Table
					label={section.title || section.section}
					columns={columnsFor(section)}
					rows={section.fields.map((f) => ({ f, s: section }))}
					key={(r) => r.f.key}
				/>
			</Section>
		{/each}

		{#if view.database}
			<Section title="Replicas" count={String(view.replicas.length)} id="settings-replicas">
				<Table
					label="Controller replicas"
					columns={REPLICA_COLUMNS}
					rows={view.replicas}
					key={(r) => r.replica_id}
				>
					{#snippet empty()}
						<EmptyState
							title={view.replicas_error
								? 'Replica heartbeats could not be read'
								: 'No replica has reported yet'}
							class="py-4"
						/>
					{/snippet}
				</Table>
			</Section>
		{/if}
	{/if}
</Page>
