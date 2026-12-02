<script lang="ts">
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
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

	const COLUMNS: Column[] = [
		{ id: 'when', label: 'When' },
		{ id: 'event', label: 'Change', fill: true },
		{ id: 'by', label: 'By', from: 'sm' },
		{ id: 'reason', label: 'Reason', from: 'md' }
	];

	const who = (e: AuditEvent) =>
		e.actor_user_id
			? (names[e.actor_user_id] ?? 'Unknown user')
			: e.actor_operator
				? `${e.actor_operator} (operator)`
				: 'Nest';
</script>

<DataTable columns={COLUMNS} rows={events} key={(e) => String(e.id)} {label}>
	{#snippet cell(e, id)}
		{#if id === 'when'}
			<span class="text-muted-foreground tabular-nums">{when(e.occurred_at)}</span>
		{:else if id === 'event'}
			{eventName(e)}
			{#if e.target_user_id && names[e.target_user_id]}
				<span class="text-muted-foreground">· {names[e.target_user_id]}</span>
			{/if}
			{#if e.resource_id && e.resource_type !== 'project' && e.resource_type !== 'user'}
				<span class="font-mono text-[12px] text-muted-foreground">{e.resource_id}</span>
			{/if}
			{#if outcomeNote(e)}
				<span class="text-destructive">({outcomeNote(e)})</span>
			{/if}
		{:else if id === 'by'}
			{who(e)}
		{:else}
			<span class="text-muted-foreground">{e.reason || '—'}</span>
		{/if}
	{/snippet}
	{#snippet empty()}No changes recorded yet.{/snippet}
</DataTable>
