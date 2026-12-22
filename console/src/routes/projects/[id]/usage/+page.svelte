<script lang="ts">
	import { Button, Section, StatTile } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import Breakdown from '#lib/components/usage/Breakdown.svelte';
	import RangePicker from '#lib/components/usage/RangePicker.svelte';
	import UsageFacts from '#lib/components/usage/UsageFacts.svelte';
	import { title } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import { UsageView } from '#lib/usage-view.svelte.ts';
	import { hours, memberName, type MemberUsage, type ProjectUsage } from '#lib/usage.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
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
		{ id: 'name', label: 'Member', minWidth: 150, value: memberName, hideable: false },
		{ id: 'email', label: 'Email', from: 'sm', minWidth: 180, value: (m) => m.email ?? '' },
		{
			id: 'role',
			label: 'Role',
			from: 'md',
			width: 90,
			value: (m) => (m.role ? title(m.role) : '')
		},
		{
			id: 'hours',
			label: 'GPU-hours',
			align: 'end',
			value: (m) => m.gpu_hours,
			format: (m) => hours(m.gpu_hours)
		},
		{ id: 'attempts', label: 'Attempts', align: 'end', from: 'sm', value: (m) => m.attempts },
		{
			id: 'uncounted',
			label: 'Not counted',
			align: 'end',
			from: 'sm',
			value: (m) => m.uncounted.total
		}
	];
	let sort = $state({ id: 'hours', desc: true });
</script>

{#if !usage}
	<Unavailable why={data.usage.ok ? 'missing' : data.usage.why} title="Usage" {breadcrumbs} />
{:else}
	<Page title="Usage" {breadcrumbs}>
		{#snippet toolbar()}
			<!-- The range and the export, under the title: the title row keeps room for the trail at any width. -->
			<div class="flex min-w-0 flex-1 items-center gap-1">
				<RangePicker bind:range={view.range} />
				<span class="flex-1"></span>
				{#if usage.members}
					<Button variant="quiet" size="bar" icon="download" href={exportHref} download
						>Export CSV</Button
					>
				{/if}
			</div>
		{/snippet}
		<div class="grid gap-6">
			<div class="grid max-w-lg grid-cols-2 gap-3">
				<StatTile title="Project GPU-hours" value={hours(usage.total.gpu_hours)} unit="GPU-hours" />
				<StatTile
					title="Your GPU-hours"
					value={hours(usage.own.gpu_hours)}
					unit="yours"
					meter={usage.total.gpu_seconds ? usage.own.gpu_seconds / usage.total.gpu_seconds : 0}
				/>
			</div>
			<UsageFacts uncounted={usage.total.uncounted} failed={view.failed} />
			<Breakdown rows={usage.total.breakdown} label="Project GPU-hours by platform and GPU type" />
			{#if usage.members}
				<Section title="Members" id="usage-members">
					<Table
						label="GPU-hours by member"
						columns={COLUMNS}
						rows={usage.members}
						key={(m) => `${m.kind}:${m.user_id}`}
						bind:sort
					/>
				</Section>
			{/if}
		</div>
	</Page>
{/if}
