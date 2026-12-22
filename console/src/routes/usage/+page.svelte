<script lang="ts">
	import { EmptyState, Section } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { title } from '#lib/messages.ts';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import { elsewhereText, hours, sumUncounted, uncountedText, type OwnUsage } from '#lib/usage.ts';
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
		{ id: 'role', label: 'Role', from: 480, width: 100, value: (p) => title(p.role) },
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
		},
		{
			id: 'uncounted',
			label: 'Not counted',
			align: 'end',
			from: 480,
			value: (p) => p.total.uncounted.total
		}
	];
	let sort = $state({ id: 'own', desc: true });
	// Attempts the Projects' totals leave out (counts only: no member is named).
	const projectsLeftOut = $derived(
		uncountedText(sumUncounted(usage.projects.map((p) => p.total.uncounted)))
	);
	const elsewhere = $derived(elsewhereText(usage.elsewhere));
</script>

{#snippet projectCell(p: Row)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/projects/[id]/usage', { id: p.id })}
		>{p.name}</a
	>
{/snippet}

<Page title="Usage">
	{#snippet toolbar()}
		<!-- The range and the export, under the title: the title row keeps room for the trail at any width. -->
		<div class="flex min-w-0 flex-1 items-center gap-1">
			<RangePicker bind:range={view.range} />
		</div>
	{/snippet}
	<div class="grid gap-6 [&>section]:mt-0!">
		<UsageFacts
			stat="{hours(usage.own.gpu_hours)} GPU-hours"
			uncounted={usage.own.uncounted}
			failed={view.failed}
		/>
		<Breakdown rows={usage.own.breakdown} label="Your GPU-hours by platform and GPU type" />
		<Section title="Your projects" id="usage-projects">
			<Table
				label="GPU-hours by project"
				columns={COLUMNS}
				rows={usage.projects}
				key={(p) => p.id}
				bind:sort
			>
				{#snippet empty()}<EmptyState title="No projects" compact />{/snippet}
			</Table>
			{#if projectsLeftOut}
				<p class="mt-2 text-body text-muted-foreground">
					In these projects’ totals: {projectsLeftOut}
				</p>
			{/if}
			{#if elsewhere}
				<p class="mt-2 text-body text-muted-foreground">{elsewhere}</p>
			{/if}
		</Section>
	</div>
</Page>
