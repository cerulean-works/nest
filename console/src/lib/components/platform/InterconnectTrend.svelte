<script lang="ts">
	import { EmptyState, hint, StateMark, type StateTone } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { interconnectReason } from '#lib/interconnect.ts';
	import { short, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import {
		chronologicalInterconnect,
		countText,
		interconnectHint,
		interconnectLabel,
		interconnectTone,
		latestInterconnect,
		summarizeInterconnect
	} from '#lib/platforms.ts';
	import type { InterconnectResult } from '#lib/types.ts';

	interface Props {
		results: InterconnectResult[] | null;
		error?: string | null;
	}

	let { results, error = null }: Props = $props();

	const rows = $derived(results ?? []);
	const summary = $derived(summarizeInterconnect(rows));
	const latest = $derived(latestInterconnect(rows));
	const timeline = $derived(chronologicalInterconnect(rows));

	// Static classes, so Tailwind keeps each one.
	const DOT: Record<StateTone, string> = {
		running: 'bg-state-running',
		finished: 'bg-state-finished',
		preempting: 'bg-state-preempting',
		failed: 'bg-state-failed',
		idle: 'bg-state-idle'
	};

	const columns: Column<InterconnectResult>[] = [
		{ id: 'status', label: m.common_status(), width: 120, cell: statusCell },
		{ id: 'run', label: m.platforms_col_run(), minWidth: 100, cell: runCell },
		{
			id: 'nodes',
			label: m.platforms_col_nodes(),
			width: 56,
			minWidth: 56,
			align: 'end',
			format: (r) => countText(r.node_count)
		},
		{
			id: 'recorded',
			label: m.platforms_col_recorded(),
			from: 'sm',
			width: 130,
			cell: recordedCell
		},
		{ id: 'reason', label: m.common_reason(), from: 'md', minWidth: 160, cell: reasonCell }
	];

	const pointLabel = (r: InterconnectResult) =>
		[interconnectLabel(r.status), r.project_name, when(r.recorded_at)].join(' · ');

	const pointHint = (r: InterconnectResult) =>
		[
			pointLabel(r),
			m.platforms_nodes({ count: countText(r.node_count) }),
			r.reason_code && interconnectReason(r.reason_code)
		]
			.filter((line): line is string => !!line)
			.join('\n');
</script>

{#snippet statusCell(r: InterconnectResult)}
	<span data-testid="trend-status" {@attach hint(interconnectHint(r.status))}>
		<StateMark state={interconnectTone(r.status)} label={interconnectLabel(r.status)} />
	</span>
{/snippet}

{#snippet runCell(r: InterconnectResult)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-mono text-small">{r.execution_id}</span>
		<span class="text-muted-foreground"> · </span>
		<a
			class="text-muted-foreground underline-offset-4 hover:underline"
			href={resolve('/admin/projects/[id]', { id: r.project_id })}
			data-testid="trend-project-link">{r.project_name}</a
		>
		{#if r.attempt > 1}
			<span class="text-muted-foreground">
				· {m.platforms_attempt({ n: countText(r.attempt) })}
			</span>
		{/if}
	</span>
{/snippet}

{#snippet recordedCell(r: InterconnectResult)}
	<span class="truncate text-muted-foreground tabular-nums" {@attach hint(when(r.recorded_at))}
		>{short(r.recorded_at)}</span
	>
{/snippet}

{#snippet reasonCell(r: InterconnectResult)}
	{#if r.reason_code}
		<span class="min-w-0 truncate text-muted-foreground" data-cell-hint
			>{interconnectReason(r.reason_code)}</span
		>
	{:else}
		<span class="text-faint">–</span>
	{/if}
{/snippet}

{#if error}
	<div data-testid="trend-error">
		<EmptyState
			icon="triangle-exclamation-point"
			tone="error"
			title={m.platforms_trend_error_title()}
			description={error}
			class="py-4"
		/>
	</div>
{:else if results === null}
	<p class="text-body text-muted-foreground" data-testid="trend-loading">{m.platforms_loading()}</p>
{:else if rows.length === 0}
	<div data-testid="trend-empty">
		<EmptyState
			icon="activity"
			title={m.platforms_trend_empty_title()}
			description={m.platforms_trend_empty_description()}
			class="py-4"
		/>
	</div>
{:else}
	<div data-testid="trend-results">
		<div class="mb-2 flex flex-wrap items-center gap-x-4 gap-y-1.5" data-testid="trend-summary">
			<div class="flex flex-wrap items-center gap-x-3 gap-y-1">
				{#each summary as entry (entry.status)}
					<span
						data-testid="trend-count-{entry.status}"
						{@attach hint(interconnectHint(entry.status))}
					>
						<StateMark
							state={entry.tone}
							label={m.platforms_status_count({
								status: interconnectLabel(entry.status),
								count: countText(entry.count)
							})}
						/>
					</span>
				{/each}
			</div>
			{#if latest}
				<span class="text-small text-muted-foreground tabular-nums" data-testid="trend-latest">
					{m.platforms_trend_latest({ when: when(latest.recorded_at) })}
				</span>
			{/if}
		</div>

		<div
			class="mb-3 flex flex-wrap gap-0.5"
			role="list"
			aria-label={m.platforms_trend_strip()}
			data-testid="trend-strip"
		>
			{#each timeline as r (r.attempt_id)}
				<span
					role="listitem"
					class={['h-3.5 w-1 rounded-full', DOT[interconnectTone(r.status)]]}
					aria-label={pointLabel(r)}
					{@attach hint(pointHint(r))}
					data-testid="trend-point"
				></span>
			{/each}
		</div>

		<Table label={m.platforms_trend_table_label()} {columns} {rows} key={(r) => r.attempt_id} />
	</div>
{/if}
