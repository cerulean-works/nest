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
		file: 'nest.toml',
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

	// One set of column stops for every table on the page, so values line up across sections.
	const KEY_WIDTH = 260;
	const columnsFor = (section: RuntimeSettingSection): Column<FieldRow>[] => [
		{ id: 'key', label: 'Setting', width: KEY_WIDTH, cell: keyCell },
		{ id: 'value', label: 'In force', minWidth: 160, cell: valueCell },
		{ id: 'source', label: 'Source', width: 140, format: (r) => SOURCES[r.f.source] ?? r.f.source },
		...(section.stored && !section.applied
			? [
					{
						id: 'stored',
						label: `Stored v${section.stored.version}`,
						minWidth: 160,
						cell: storedCell
					} satisfies Column<FieldRow>
				]
			: [])
	];

	const REPLICA_COLUMNS: Column<Replica>[] = [
		{ id: 'replica', label: 'Replica', width: KEY_WIDTH, cell: replicaCell },
		{ id: 'heartbeat', label: 'Last heartbeat', minWidth: 160, cell: heartbeatCell },
		{ id: 'version', label: 'Nest', width: 140, format: (r) => r.nest_version ?? '—' },
		{ id: 'drift', label: 'Differs from stored', minWidth: 160, cell: driftCell }
	];

	/** Why a stored version isn't usable, in one line, with what to do next. */
	function storedNotice(s: RuntimeSettingSection): string | null {
		if (!s.stored || s.valid) return null;
		const why = s.problems.join('; ');
		return s.applied
			? `Version ${s.stored.version} doesn’t load, so none of its values is used: ${why}. Store a corrected version.`
			: `Version ${s.stored.version} is stored but doesn’t load: ${why}.`;
	}
</script>

{#snippet keyCell({ f }: FieldRow)}
	<span class="min-w-0 truncate font-mono text-small" {@attach hint(f.env)}>{f.key}</span>
{/snippet}

{#snippet valueCell({ f }: FieldRow)}
	<span class="min-w-0 truncate {f.value === null ? 'text-muted-foreground' : ''}"
		>{shown(f.value)}</span
	>
{/snippet}

{#snippet storedCell({ f, s }: FieldRow)}
	{#if !s.valid}
		<span class="text-muted-foreground">—</span>
	{:else if f.drifted}
		<span class="min-w-0 truncate text-destructive" {@attach hint('Differs from what’s in force')}
			>{shown(f.stored)}</span
		>
	{:else}
		<span class="min-w-0 truncate text-muted-foreground">{shown(f.stored)}</span>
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
		{#if view.sections.some((s) => s.stored && !s.applied)}
			<Notice tone="bad" class="mt-2 max-w-2xl">
				The database stores settings this Nest version can’t apply. It keeps its environment and
				nest.toml values until restarted, then refuses to start: deploy a version that supports
				database settings.
			</Notice>
		{/if}

		{#each view.sections as section (section.section)}
			{@const notice = storedNotice(section)}
			<Section title={section.title || section.section} id={`settings-${section.section}`}>
				{#if notice}
					<Notice tone="bad" class="mb-3 max-w-2xl">{notice}</Notice>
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
