<script lang="ts">
	import '../../../routes/layout.css';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import ResourcesCell from './ResourcesCell.svelte';
	import type { Resources } from '#lib/executions.ts';

	let { width, rows }: { width: number; rows: { id: string; resources: Resources }[] } = $props();

	// The Executions page's columns, so the cell is measured in the table it is shown in.
	const COLUMNS: Column<{ id: string; resources: Resources }>[] = [
		{ id: 'id', label: 'Execution', minWidth: 160, format: (r) => r.id },
		{ id: 'state', label: 'State', width: 150, format: () => 'Succeeded' },
		{ id: 'created', label: 'Accepted', from: 'sm', width: 140, format: () => '2 h ago' },
		{ id: 'elapsed', label: 'Duration', align: 'end', from: 'md', format: () => '12 min 03 s' },
		{ id: 'owner', label: 'Submitter', from: 'lg', width: 140, format: () => 'someone' },
		{ id: 'shape', label: 'Resources', from: 'lg', minWidth: 170, cell: shapeCell },
		{ id: 'job', label: 'Slurm job', align: 'end', from: 'lg', format: () => '123456' }
	];
</script>

{#snippet shapeCell(r: { id: string; resources: Resources })}
	<ResourcesCell resources={r.resources} />
{/snippet}

<!-- The window's width less the sidebar, in the real Page, so the cap is measured too. -->
<div data-testid="frame" style:width="{width}px" style:overflow="hidden" class="flex h-[600px]">
	<Page title="Executions" wide>
		<Table label="Executions" columns={COLUMNS} {rows} key={(r) => r.id} />
	</Page>
</div>
