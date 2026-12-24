<script lang="ts">
	import { EmptyState } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { AuditEvent } from '#lib/types.ts';
	import { eventName, outcomeNote } from './admin.ts';

	interface Props {
		events: AuditEvent[];
		/** Names of the people involved, by user ID. */
		names: Record<string, string>;
		label: string;
	}

	let { events, names, label }: Props = $props();

	const who = (e: AuditEvent) =>
		e.actor_user_id
			? (names[e.actor_user_id] ?? m.adminu_unknown_user())
			: e.actor_operator
				? m.adminu_by_operator({ name: e.actor_operator })
				: 'Nest';

	const columns: Column<AuditEvent>[] = [
		{ id: 'when', label: m.adminu_col_when(), width: 150, cell: whenCell },
		{ id: 'event', label: m.adminu_col_change(), cell: eventCell },
		{ id: 'by', label: m.adminu_col_by(), from: 'sm', width: 180, format: who },
		{ id: 'reason', label: m.adminu_col_reason(), from: 'md', cell: reasonCell }
	];
</script>

{#snippet whenCell(e: AuditEvent)}
	<span class="truncate text-muted-foreground tabular-nums">{when(e.occurred_at)}</span>
{/snippet}

{#snippet eventCell(e: AuditEvent)}
	<span class="min-w-0 truncate" data-cell-hint>
		{eventName(e)}
		{#if e.target_user_id && names[e.target_user_id]}
			<span class="text-muted-foreground">· {names[e.target_user_id]}</span>
		{/if}
		{#if e.resource_id && e.resource_type !== 'project' && e.resource_type !== 'user'}
			<span class="font-mono text-small text-muted-foreground">{e.resource_id}</span>
		{/if}
		{#if outcomeNote(e)}
			<span class="text-destructive">({outcomeNote(e)})</span>
		{/if}
	</span>
{/snippet}

{#snippet reasonCell(e: AuditEvent)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{e.note}</span>
{/snippet}

<Table {columns} rows={events} key={(e) => String(e.id)} {label}>
	{#snippet empty()}<EmptyState title={m.adminu_no_changes_yet()} class="py-4" />{/snippet}
</Table>
