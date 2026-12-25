<script lang="ts">
	import { Section } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { breakdownLabel, hours, type BreakdownRow } from '#lib/usage.ts';

	let { rows, label }: { rows: BreakdownRow[]; label: string } = $props();

	const COLUMNS: Column<BreakdownRow>[] = [
		{ id: 'name', label: m.usage_col_platform_gpu_type(), minWidth: 180, value: breakdownLabel },
		{
			id: 'hours',
			label: m.usage_gpu_hours(),
			align: 'end',
			value: (r) => r.gpu_hours,
			format: (r) => hours(r.gpu_hours)
		},
		{
			id: 'attempts',
			label: m.usage_attempts(),
			align: 'end',
			from: 'sm',
			value: (r) => r.attempts
		}
	];
	let sort = $state({ id: 'hours', desc: true });
</script>

<!-- Only when there is more than one Platform or GPU type: one row would repeat the total. -->
{#if rows.length > 1}
	<Section title={m.usage_by_platform_gpu_type()} id="usage-breakdown">
		<Table
			{label}
			columns={COLUMNS}
			{rows}
			key={(r) => `${r.platform?.id}:${r.gpu_type}`}
			bind:sort
		/>
	</Section>
{/if}
