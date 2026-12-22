<script lang="ts">
	import { EmptyState, Button, Section } from '@cerulean-works/ui';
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
		{ id: 'email', label: 'Email', from: 672, minWidth: 180, value: (m) => m.email ?? '' },
		{
			id: 'role',
			label: 'Role',
			from: 896,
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
		{ id: 'attempts', label: 'Attempts', align: 'end', from: 480, value: (m) => m.attempts },
		{
			id: 'uncounted',
			label: 'Not counted',
			align: 'end',
			from: 672,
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
					<Button
						variant="quiet"
						size="bar"
						icon="download"
						href={usage.members.length ? exportHref : undefined}
						disabled={!usage.members.length}
						download>Export CSV</Button
					>
				{/if}
			</div>
		{/snippet}
		<div class="grid gap-6 [&>section]:mt-0!">
			<UsageFacts
				stat="{hours(usage.total.gpu_hours)} GPU-hours{usage.own.gpu_seconds
					? `, ${hours(usage.own.gpu_hours)} yours`
					: ''}"
				uncounted={usage.total.uncounted}
				failed={view.failed}
			/>
			<Breakdown rows={usage.total.breakdown} label="Project GPU-hours by platform and GPU type" />
			{#if usage.members}
				<Section title="Members" id="usage-members">
					<Table
						label="GPU-hours by member"
						columns={COLUMNS}
						rows={usage.members}
						key={(m) => `${m.kind}:${m.user_id}`}
						bind:sort
					>
						{#snippet empty()}<EmptyState title="No GPU-hours in this range" compact />{/snippet}
					</Table>
				</Section>
			{/if}
		</div>
	</Page>
{/if}
