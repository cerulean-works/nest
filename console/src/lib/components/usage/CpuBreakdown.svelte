<script lang="ts">
	import { Section } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { hours, type CpuBreakdownRow } from '#lib/usage.ts';

	let { rows, label }: { rows: CpuBreakdownRow[]; label: string } = $props();

	const COLUMNS: Column<CpuBreakdownRow>[] = [
		{
			id: 'name',
			label: m.nav_platform(),
			minWidth: 180,
			value: (r) => r.platform?.name ?? m.usage_unknown_platform()
		},
		{
			id: 'hours',
			label: m.usage_cpu_hours(),
			align: 'end',
			value: (r) => r.cpu_hours,
			format: (r) => hours(r.cpu_hours)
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

<!-- Only when there is more than one Platform: one row would repeat the total. -->
{#if rows.length > 1}
	<Section title={m.usage_cpu_by_platform()} id="usage-cpu-breakdown">
		<Table {label} columns={COLUMNS} {rows} key={(r) => `${r.platform?.id}`} bind:sort />
	</Section>
{/if}
