<script lang="ts">
	import { EmptyState, Button, Section } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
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
		p.user_id ? (userNames.get(p.user_id) ?? p.user_id) : 'CI service identity';

	const figures = <R extends { gpu_hours: number; attempts: number; uncounted: { total: number } }>(
		hideCounts = false
	): Column<R>[] => [
		{
			id: 'hours',
			label: 'GPU-hours',
			align: 'end',
			value: (r) => r.gpu_hours,
			format: (r) => hours(r.gpu_hours)
		},
		{ id: 'attempts', label: 'Attempts', align: 'end', from: 480, value: (r) => r.attempts },
		...(hideCounts
			? []
			: [
					{
						id: 'uncounted',
						label: 'Not counted',
						align: 'end' as const,
						from: 672 as const,
						value: (r: R) => r.uncounted.total
					}
				])
	];
	const PROJECTS: Column<ProjectRow>[] = [
		{ id: 'name', label: 'Project', minWidth: 160, value: (p) => p.name, cell: projectCell },
		...figures<ProjectRow>()
	];
	const USERS: Column<UserRow>[] = [
		{
			id: 'name',
			label: 'User',
			minWidth: 150,
			value: (u) => u.display_name ?? u.email ?? u.id,
			cell: userCell
		},
		{ id: 'email', label: 'Email', from: 672, minWidth: 180, value: (u) => u.email ?? '' },
		...figures<UserRow>()
	];
	const PAIRS: Column<PairRow>[] = [
		{ id: 'user', label: 'User', minWidth: 150, value: owner },
		{
			id: 'project',
			label: 'Project',
			minWidth: 150,
			value: (p) => projectNames.get(p.project_id) ?? p.project_id
		},
		{
			id: 'hours',
			label: 'GPU-hours',
			align: 'end',
			value: (p) => p.gpu_hours,
			format: (p) => hours(p.gpu_hours)
		},
		{ id: 'attempts', label: 'Attempts', align: 'end', from: 480, value: (p) => p.attempts },
		{
			id: 'uncounted',
			label: 'Not counted',
			align: 'end',
			from: 672,
			value: (p) => p.uncounted.total
		}
	];
	let projectSort = $state({ id: 'hours', desc: true });
	let userSort = $state({ id: 'hours', desc: true });
	let pairSort = $state({ id: 'hours', desc: true });
</script>

{#snippet projectCell(p: ProjectRow)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/projects/[id]', { id: p.id })}
		>{p.name}{#if p.deleted}<span class="text-muted-foreground"> (deleted)</span>{/if}</a
	>
{/snippet}

{#snippet userCell(u: UserRow)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/users/[id]', { id: u.id })}
		>{u.display_name ?? u.email ?? u.id}</a
	>
{/snippet}

{#if usage}
	<Page title="Usage" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]}>
		{#snippet toolbar()}
			<!-- The range and the export, under the title: the title row keeps room for the trail at any width. -->
			<div class="flex min-w-0 flex-1 items-center gap-1">
				<RangePicker bind:range={view.range} />
				<span class="flex-1"></span>
				<Button
					variant="quiet"
					size="bar"
					icon="download"
					href={usage.projects.length ? exportHref : undefined}
					disabled={!usage.projects.length}
					download>Export CSV</Button
				>
			</div>
		{/snippet}
		<div class="grid gap-6 [&>section]:mt-0!">
			<UsageFacts
				stat="{hours(usage.total.gpu_hours)} GPU-hours across every project"
				uncounted={usage.total.uncounted}
				failed={view.failed}
			/>
			<Breakdown rows={usage.total.breakdown} label="GPU-hours by platform and GPU type" />
			<Section title="Projects" id="usage-projects">
				<Table
					label="GPU-hours by project"
					columns={PROJECTS}
					rows={usage.projects}
					key={(p) => p.id}
					bind:sort={projectSort}
				>
					{#snippet empty()}<EmptyState title="No GPU-hours in this range" compact />{/snippet}
				</Table>
			</Section>
			<Section title="Users" id="usage-users">
				<Table
					label="GPU-hours by user"
					columns={USERS}
					rows={usage.users}
					key={(u) => u.id}
					bind:sort={userSort}
				>
					{#snippet empty()}<EmptyState title="No GPU-hours in this range" compact />{/snippet}
				</Table>
			</Section>
			<Section title="Users in Projects" id="usage-pairs">
				<Table
					label="GPU-hours by user and project"
					columns={PAIRS}
					rows={usage.pairs}
					key={(p) => `${p.user_id ?? p.service_principal_id}:${p.project_id}`}
					bind:sort={pairSort}
				>
					{#snippet empty()}<EmptyState title="No GPU-hours in this range" compact />{/snippet}
				</Table>
			</Section>
		</div>
	</Page>
{/if}
