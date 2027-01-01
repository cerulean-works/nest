<script lang="ts">
	import { invalidateAll } from '$app/navigation';
	import { Button, hint, Section, StatTile } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import CpuBreakdown from '#lib/components/usage/CpuBreakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import {
		cpuUncountedText,
		elsewhereText,
		hours,
		leftOutDifferently,
		rangeQuery,
		readOwnUsage,
		sumUncounted,
		uncountedText,
		type OwnUsage
	} from '#lib/usage.ts';
	import { downloadCsv, ownUsageCsv, ownUsageCsvFilename } from './usage-csv.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	// The load's answer is null only while its own error is shown; the page then draws no figure.
	const view = new UsageView<OwnUsage>(
		() => '/api/usage',
		() => data.usage as OwnUsage,
		(_, query, timeoutMs) => readOwnUsage(undefined, timeoutMs, query)
	);
	const usage = $derived(view.value);
	// The successful answer on screen is the one for the range picked; export it in the browser.
	const canExport = $derived(!!usage && view.current);
	const incompleteRange = $derived(view.range.kind === 'custom' && rangeQuery(view.range) === null);
	function exportCsv() {
		if (!usage || !view.current) return;
		downloadCsv(ownUsageCsvFilename(usage), ownUsageCsv(usage));
	}

	type Row = OwnUsage['projects'][number];
	const COLUMNS: Column<Row>[] = [
		{
			id: 'name',
			label: m.common_project(),
			minWidth: 160,
			value: (p) => p.name,
			cell: projectCell
		},
		{ id: 'role', label: m.common_role(), from: 'sm', width: 100, value: (p) => roleLabel(p.role) },
		{
			id: 'own',
			label: m.usage_col_yours(),
			align: 'end',
			value: (p) => p.own.gpu_hours,
			format: (p) => hours(p.own.gpu_hours)
		},
		{
			id: 'cpu_own',
			label: m.usage_col_yours_cpu(),
			align: 'end',
			value: (p) => p.own.cpu_hours,
			format: (p) => hours(p.own.cpu_hours)
		},
		{
			id: 'total',
			label: m.usage_col_project_total(),
			align: 'end',
			value: (p) => p.total.gpu_hours,
			format: (p) => hours(p.total.gpu_hours)
		},
		{
			id: 'cpu_total',
			label: m.usage_col_project_total_cpu(),
			align: 'end',
			value: (p) => p.total.cpu_hours,
			format: (p) => hours(p.total.cpu_hours)
		},
		{
			id: 'uncounted',
			label: m.usage_col_not_counted(),
			align: 'end',
			from: 'sm',
			value: (p) => p.total.uncounted.total
		}
	];
	let sort = $state({ id: 'own', desc: true });
	// Attempts the Projects' totals leave out (counts only: no member is named).
	const projectsUncounted = $derived(sumUncounted(usage.projects.map((p) => p.total.uncounted)));
	const projectsLeftOut = $derived(uncountedText(projectsUncounted));
	const projectsCpuUncounted = $derived(
		sumUncounted(usage.projects.map((p) => p.total.cpu_uncounted))
	);
	const projectsCpuLeftOut = $derived(cpuUncountedText(projectsCpuUncounted, projectsUncounted));
	const elsewhere = $derived(elsewhereText(usage.elsewhere));
</script>

{#snippet projectCell(p: Row)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/projects/[id]/usage', { id: p.id })}
		>{p.name}</a
	>
{/snippet}

<Page title={m.nav_gpu_usage()}>
	{#snippet actions()}
		<RangePicker bind:range={view.range} />
		<Button
			variant="quiet"
			size="bar"
			icon="download"
			disabled={!canExport}
			{@attach hint(canExport ? '' : m.usage_export_unavailable())}
			onclick={exportCsv}
		>
			{m.usage_export_csv()}
		</Button>
	{/snippet}
	{#if usage}
		<div class="grid gap-6">
			<div class="grid max-w-xl grid-cols-2 gap-3">
				<StatTile
					title={m.usage_your_gpu_hours()}
					value={hours(usage.own.gpu_hours)}
					unit={m.usage_gpu_hours()}
				/>
				<StatTile
					title={m.usage_your_cpu_hours()}
					value={hours(usage.own.cpu_hours)}
					unit={m.usage_cpu_hours()}
				/>
			</div>
			<div class="grid max-w-2xl gap-2">
				{#if incompleteRange}
					<Notice tone="warn">{m.usage_range_incomplete()}</Notice>
				{/if}
				<UsageFacts
					uncounted={usage.own.uncounted}
					cpuUncounted={usage.own.cpu_uncounted}
					failed={view.failed}
					stale={view.stale}
					retry={() => view.retry()}
				/>
				<p class="text-body text-muted-foreground">{m.usage_not_billing()}</p>
			</div>
			<Breakdown rows={usage.own.breakdown} label={m.usage_your_by_platform()} />
			<CpuBreakdown rows={usage.own.cpu_breakdown} label={m.usage_cpu_by_platform()} />
			<Section title={m.usage_your_projects()} id="usage-projects">
				<Table
					label={m.usage_by_project()}
					columns={COLUMNS}
					rows={usage.projects}
					key={(p) => p.id}
					bind:sort
				/>
				{#if projectsLeftOut}
					<p class="mt-2 text-body text-muted-foreground">
						{leftOutDifferently(projectsCpuUncounted, projectsUncounted)
							? m.usage_projects_left_out_gpu({ left: projectsLeftOut })
							: m.usage_projects_left_out({ left: projectsLeftOut })}
					</p>
				{/if}
				{#if projectsCpuLeftOut}
					<p class="mt-2 text-body text-muted-foreground">
						{m.usage_projects_left_out_cpu({ left: projectsCpuLeftOut })}
					</p>
				{/if}
				{#if elsewhere}
					<p class="mt-2 text-body text-muted-foreground">{elsewhere}</p>
				{/if}
			</Section>
		</div>
	{:else}
		<!-- The load's answer could not be read, or never came: no figure is drawn from it. -->
		<Notice tone="bad" class="max-w-2xl">
			<p>{data.loadError ?? m.usage_read_failed()}</p>
			<Button size="sm" class="mt-2" onclick={() => void invalidateAll()}
				>{m.common_try_again()}</Button
			>
		</Notice>
	{/if}
</Page>
