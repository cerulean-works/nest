<script lang="ts">
	import { Button, Section, StatTile } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import CpuBreakdown from '#lib/components/usage/CpuBreakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf } from '#lib/projects.ts';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import { hours, memberName, type MemberUsage, type ProjectUsage } from '#lib/usage.ts';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);

	const view = new UsageView<ProjectUsage | null>(
		() => `/api/projects/${q(data.id)}/usage`,
		() => (data.usage.ok ? data.usage.value : null)
	);
	const usage = $derived(view.value);
	const exportHref = $derived(
		`/api/projects/${q(data.id)}/usage${view.query || '?'}${view.query ? '&' : ''}format=csv`
	);

	const COLUMNS: Column<MemberUsage>[] = [
		{ id: 'name', label: m.usage_col_member(), minWidth: 150, value: memberName, hideable: false },
		{
			id: 'email',
			label: m.common_email(),
			from: 'md',
			minWidth: 180,
			value: (r) => r.email ?? ''
		},
		{
			id: 'role',
			label: m.common_role(),
			from: 'lg',
			width: 90,
			value: (r) => (r.role ? roleLabel(r.role) : '')
		},
		{
			id: 'hours',
			label: m.usage_gpu_hours(),
			align: 'end',
			value: (r) => r.gpu_hours,
			format: (r) => hours(r.gpu_hours)
		},
		{
			id: 'cpu_hours',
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
		},
		{
			id: 'uncounted',
			label: m.usage_col_not_counted(),
			align: 'end',
			from: 'md',
			value: (r) => r.uncounted.total
		}
	];
	let sort = $state({ id: 'hours', desc: true });
</script>

{#if !usage}
	<Unavailable
		why={data.usage.ok ? 'missing' : data.usage.why}
		title={m.nav_gpu_usage()}
		{breadcrumbs}
	/>
{:else}
	<Page title={m.nav_gpu_usage()} {breadcrumbs}>
		{#snippet actions()}
			<RangePicker bind:range={view.range} />
			{#if usage.members}
				<Button variant="quiet" size="bar" icon="download" href={exportHref} download
					>{m.usage_export_csv()}</Button
				>
			{/if}
		{/snippet}
		<div class="grid gap-6">
			<div class="grid max-w-2xl grid-cols-2 gap-3 sm:grid-cols-4">
				<StatTile
					title={m.usage_project_gpu_hours()}
					value={hours(usage.total.gpu_hours)}
					unit={m.usage_gpu_hours()}
				/>
				<StatTile
					title={m.usage_project_cpu_hours()}
					value={hours(usage.total.cpu_hours)}
					unit={m.usage_cpu_hours()}
				/>
				<StatTile
					title={m.usage_your_gpu_hours()}
					value={hours(usage.own.gpu_hours)}
					unit={m.usage_unit_yours()}
					meter={usage.total.gpu_seconds ? usage.own.gpu_seconds / usage.total.gpu_seconds : 0}
				/>
				<StatTile
					title={m.usage_your_cpu_hours()}
					value={hours(usage.own.cpu_hours)}
					unit={m.usage_unit_yours()}
					meter={usage.total.cpu_seconds ? usage.own.cpu_seconds / usage.total.cpu_seconds : 0}
				/>
			</div>
			<UsageFacts
				uncounted={usage.total.uncounted}
				cpuUncounted={usage.total.cpu_uncounted}
				failed={view.failed}
				stale={view.stale}
				retry={() => view.retry()}
			/>
			<Breakdown rows={usage.total.breakdown} label={m.usage_project_by_platform()} />
			<CpuBreakdown rows={usage.total.cpu_breakdown} label={m.usage_cpu_by_platform()} />
			{#if usage.members}
				<Section title={m.nav_members()} id="usage-members">
					<Table
						label={m.usage_by_member()}
						columns={COLUMNS}
						rows={usage.members}
						key={(r) => `${r.kind}:${r.user_id}`}
						bind:sort
					/>
				</Section>
			{/if}
		</div>
	</Page>
{/if}
