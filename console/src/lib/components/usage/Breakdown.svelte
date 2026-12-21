<script lang="ts">
	import { Section } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { breakdownLabel, hours, type BreakdownRow } from '#lib/usage.ts';

	let { rows, label }: { rows: BreakdownRow[]; label: string } = $props();

	const COLUMNS: Column<BreakdownRow>[] = [
		{ id: 'name', label: 'Platform · GPU type', minWidth: 180, value: breakdownLabel },
		{
			id: 'hours',
			label: 'GPU-hours',
			align: 'end',
			value: (r) => r.gpu_hours,
			format: (r) => hours(r.gpu_hours)
		},
		{ id: 'attempts', label: 'Attempts', align: 'end', from: 'sm', value: (r) => r.attempts }
	];
	let sort = $state({ id: 'hours', desc: true });
</script>

<!-- Only when there is more than one Platform or GPU type: one row would repeat the total. -->
{#if rows.length > 1}
	<Section title="By Platform and GPU type" id="usage-breakdown">
		<Table
			{label}
			columns={COLUMNS}
			{rows}
			key={(r) => `${r.platform?.id}:${r.gpu_type}`}
			bind:sort
		/>
	</Section>
{/if}
