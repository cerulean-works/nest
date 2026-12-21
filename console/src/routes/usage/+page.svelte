<script lang="ts">
	import { Section, StatTile } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { title } from '#lib/messages.ts';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import { hours, type OwnUsage } from '#lib/usage.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const view = new UsageView<OwnUsage>(
		() => '/api/usage',
		() => data.usage
	);
	const usage = $derived(view.value);

	type Row = OwnUsage['projects'][number];
	const COLUMNS: Column<Row>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, value: (p) => p.name, cell: projectCell },
		{ id: 'role', label: 'Role', from: 'sm', width: 100, value: (p) => title(p.role) },
		{
			id: 'own',
			label: 'Yours',
			align: 'end',
			value: (p) => p.own.gpu_hours,
			format: (p) => hours(p.own.gpu_hours)
		},
		{
			id: 'total',
			label: 'Project total',
			align: 'end',
			value: (p) => p.total.gpu_hours,
			format: (p) => hours(p.total.gpu_hours)
		}
	];
	let sort = $state({ id: 'own', desc: true });
</script>

{#snippet projectCell(p: Row)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/projects/[id]/usage', { id: p.id })}
		>{p.name}</a
	>
{/snippet}

<Page title="GPU usage">
	{#snippet actions()}
		<RangePicker bind:range={view.range} />
	{/snippet}
	<div class="grid gap-6">
		<div class="grid max-w-xs">
			<StatTile title="Your GPU-hours" value={hours(usage.own.gpu_hours)} unit="GPU-hours" />
		</div>
		<UsageFacts uncounted={usage.own.uncounted} failed={view.failed} />
		<Breakdown rows={usage.own.breakdown} label="Your GPU-hours by Platform and GPU type" />
		<Section title="Your Projects" id="usage-projects">
			<Table
				label="GPU-hours by Project"
				columns={COLUMNS}
				rows={usage.projects}
				key={(p) => p.id}
				bind:sort
			/>
			{#if usage.elsewhere.gpu_seconds}
				<p class="mt-2 text-body text-muted-foreground">
					And {hours(usage.elsewhere.gpu_hours)} GPU-hours in Projects you no longer belong to.
				</p>
			{/if}
		</Section>
	</div>
</Page>
