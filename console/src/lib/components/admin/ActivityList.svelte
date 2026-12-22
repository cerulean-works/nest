<script lang="ts">
	import { EmptyState } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { when } from '#lib/messages.ts';
	import type { AuditEvent } from '#lib/types.ts';
	import { eventName, outcomeNote } from './admin.ts';

	interface Props {
		events: AuditEvent[];
		/** Names of the people involved, by user ID. */
		names: Record<string, string>;
		label: string;
	}

	let { events, names, label }: Props = $props();

	const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-|^[0-9a-f]{16,}$|^\d+$/i;

	const who = (e: AuditEvent) =>
		e.actor_user_id
			? (names[e.actor_user_id] ?? 'Unknown user')
			: e.actor_operator
				? `${e.actor_operator} (operator)`
				: 'Nest';

	const columns: Column<AuditEvent>[] = [
		{ id: 'when', label: 'When', value: (e) => new Date(e.occurred_at), cell: whenCell },
		{ id: 'event', label: 'Change', cell: eventCell },
		{ id: 'by', label: 'By', from: 'sm', width: 180, format: who },
		{ id: 'reason', label: 'Reason', from: 'sm', cell: reasonCell }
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
		<!-- What it acted on, when that is a name (a provider); never a bare ID or row number. -->
		{#if e.resource_id && e.resource_type !== 'project' && e.resource_type !== 'user' && !ID.test(e.resource_id)}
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
	{#snippet empty()}<EmptyState title="No changes recorded yet" compact />{/snippet}
</Table>
