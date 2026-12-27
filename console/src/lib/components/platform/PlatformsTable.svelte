<script lang="ts">
	import { EmptyState, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { platformName, title } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { platformSource, platformStatus } from '#lib/platforms.ts';
	import type { Platform } from '#lib/types.ts';

	let { platforms }: { platforms: Platform[] } = $props();

	const columns: Column<Platform>[] = [
		{ id: 'name', label: m.common_name(), minWidth: 170, cell: nameCell },
		{ id: 'slug', label: m.platforms_col_slug(), from: 'sm', width: 130, cell: slugCell },
		{
			id: 'operator',
			label: m.platforms_col_operator(),
			from: 'md',
			minWidth: 110,
			format: (p) => p.operator_name ?? '—'
		},
		{
			id: 'scheduler',
			label: m.platforms_col_scheduler(),
			from: 'lg',
			width: 100,
			format: (p) => (p.scheduler ? title(p.scheduler) : '—')
		},
		{
			id: 'source',
			label: m.platforms_col_source(),
			from: 'lg',
			width: 120,
			format: (p) => platformSource(p.source)
		},
		{ id: 'status', label: m.common_status(), width: 120, cell: statusCell }
	];
</script>

{#snippet nameCell(p: Platform)}
	<span class="flex min-w-0 items-center gap-1.5">
		<span class="min-w-0 truncate" data-cell-hint>{platformName(p)}</span>
		{#if p.is_default}
			<StateMark state="running" label={m.common_default()} class="flex-none" />
		{/if}
	</span>
{/snippet}

{#snippet slugCell(p: Platform)}
	<span class="min-w-0 truncate font-mono text-small" data-cell-hint>{p.slug}</span>
{/snippet}

{#snippet statusCell(p: Platform)}
	{@const state = platformStatus(p.status)}
	<StateMark state={state.tone} label={state.label} />
{/snippet}

<Table
	label={m.nav_platforms()}
	{columns}
	rows={platforms}
	key={(p) => p.id}
	href={(p) => resolve('/admin/platforms/[ref]', { ref: p.slug })}
	rowLabel={(p) => p.display_name}
>
	{#snippet empty()}
		<EmptyState icon="server" title={m.platforms_empty_title()} class="py-4" />
	{/snippet}
</Table>
