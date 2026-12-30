<script lang="ts">
	import { Button, Section, StatTile } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import CpuBreakdown from '#lib/components/usage/CpuBreakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import { hours, type AdminUsage } from '#lib/usage.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	// The layout shows "not available" to anyone else; this page renders only for admins.
	const view = new UsageView<AdminUsage | null>(
		() => '/api/admin/usage',
		() => data.usage
	);
	const usage = $derived(view.value);
	const exportHref = $derived(
		`/api/admin/usage${view.query || '?'}${view.query ? '&' : ''}format=csv`
	);

	type ProjectRow = AdminUsage['projects'][number];
	type UserRow = AdminUsage['users'][number];
	type PairRow = AdminUsage['pairs'][number];

	const projectNames = $derived(new Map(usage?.projects.map((p) => [p.id, p.name]) ?? []));
	const userNames = $derived(
		new Map(usage?.users.map((u) => [u.id, u.display_name ?? u.email ?? u.id]) ?? [])
	);
	const owner = (p: PairRow) =>
		p.user_id ? (userNames.get(p.user_id) ?? p.user_id) : m.usage_service_identity();

	const figures = <
		R extends {
			gpu_hours: number;
			cpu_hours: number;
			attempts: number;
			uncounted: { total: number };
		}
	>(
		hideCounts = false
	): Column<R>[] => [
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
		...(hideCounts
			? []
			: [
					{
						id: 'uncounted',
						label: m.usage_col_not_counted(),
						align: 'end' as const,
						from: 'md' as const,
						value: (r: R) => r.uncounted.total
					}
				])
	];
	const PROJECTS: Column<ProjectRow>[] = [
		{
			id: 'name',
			label: m.common_project(),
			minWidth: 160,
			value: (p) => p.name,
			cell: projectCell
		},
		...figures<ProjectRow>()
	];
	const USERS: Column<UserRow>[] = [
		{
			id: 'name',
			label: m.usage_col_user(),
			minWidth: 150,
			value: (u) => u.display_name ?? u.email ?? u.id,
			cell: userCell
		},
		{
			id: 'email',
			label: m.common_email(),
			from: 'md',
			minWidth: 180,
			value: (u) => u.email ?? ''
		},
		...figures<UserRow>()
	];
	const PAIRS: Column<PairRow>[] = [
		{ id: 'user', label: m.usage_col_user(), minWidth: 150, value: owner },
		{
			id: 'project',
			label: m.common_project(),
			minWidth: 150,
			value: (p) => projectNames.get(p.project_id) ?? p.project_id
		},
		{
			id: 'hours',
			label: m.usage_gpu_hours(),
			align: 'end',
			value: (p) => p.gpu_hours,
			format: (p) => hours(p.gpu_hours)
		},
		{
			id: 'cpu_hours',
			label: m.usage_cpu_hours(),
			align: 'end',
			value: (p) => p.cpu_hours,
			format: (p) => hours(p.cpu_hours)
		},
		{
			id: 'attempts',
			label: m.usage_attempts(),
			align: 'end',
			from: 'sm',
			value: (p) => p.attempts
		},
		{
			id: 'uncounted',
			label: m.usage_col_not_counted(),
			align: 'end',
			from: 'md',
			value: (p) => p.uncounted.total
		}
	];
	let projectSort = $state({ id: 'hours', desc: true });
	let userSort = $state({ id: 'hours', desc: true });
	let pairSort = $state({ id: 'hours', desc: true });
</script>

{#snippet projectCell(p: ProjectRow)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/projects/[id]', { id: p.id })}
		>{p.name}{#if p.deleted}<span class="text-muted-foreground">{m.usage_deleted()}</span>{/if}</a
	>
{/snippet}

{#snippet userCell(u: UserRow)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/users/[id]', { id: u.id })}
		>{u.display_name ?? u.email ?? u.id}</a
	>
{/snippet}

{#if usage}
	<Page title={m.nav_usage()} wide>
		{#snippet actions()}
			<RangePicker bind:range={view.range} />
			<Button variant="quiet" size="bar" icon="download" href={exportHref} download
				>{m.usage_export_csv()}</Button
			>
		{/snippet}
		<div class="grid gap-6">
			<div class="grid max-w-xl grid-cols-2 gap-3">
				<StatTile
					title={m.usage_every_project()}
					value={hours(usage.total.gpu_hours)}
					unit={m.usage_gpu_hours()}
				/>
				<StatTile
					title={m.usage_every_project_cpu_hours()}
					value={hours(usage.total.cpu_hours)}
					unit={m.usage_cpu_hours()}
				/>
			</div>
			<UsageFacts
				uncounted={usage.total.uncounted}
				cpuUncounted={usage.total.cpu_uncounted}
				failed={view.failed}
				stale={view.stale}
				retry={() => view.retry()}
			/>
			<Breakdown rows={usage.total.breakdown} label={m.usage_all_by_platform()} />
			<CpuBreakdown rows={usage.total.cpu_breakdown} label={m.usage_cpu_by_platform()} />
			<Section title={m.nav_projects()} id="usage-projects">
				<Table
					label={m.usage_by_project()}
					columns={PROJECTS}
					rows={usage.projects}
					key={(p) => p.id}
					bind:sort={projectSort}
				/>
			</Section>
			<Section title={m.nav_users()} id="usage-users">
				<Table
					label={m.usage_by_user()}
					columns={USERS}
					rows={usage.users}
					key={(u) => u.id}
					bind:sort={userSort}
				/>
			</Section>
			<Section title={m.usage_users_in_projects()} id="usage-pairs">
				<Table
					label={m.usage_by_user_project()}
					columns={PAIRS}
					rows={usage.pairs}
					key={(p) => `${p.user_id ?? p.service_principal_id}:${p.project_id}`}
					bind:sort={pairSort}
				/>
			</Section>
		</div>
	</Page>
{/if}
