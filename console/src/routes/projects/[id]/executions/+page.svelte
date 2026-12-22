<script lang="ts">
	import {
		Button,
		CopyButton,
		EmptyState,
		getPalette,
		hint,
		StateMark,
		ViewBar,
		type Level,
		type ViewFilter
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import ResourcesCell from '#lib/components/executions/ResourcesCell.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import {
		elapsed,
		listQuery,
		PAGE_SIZE,
		RANGES,
		since,
		STATES,
		stateLabel,
		submitter,
		toneOf,
		type ExecutionList,
		type ExecutionRow
	} from '#lib/executions.ts';
	import { describe, short, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import { pageActions } from '#lib/page-actions.svelte.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const path = $derived(`/api/projects/${q(data.id)}/executions`);

	// The first page comes with the page; filters and further pages are read in place.
	const first = $derived(data.first?.ok ? data.first.value : null);
	const ANY = 'any';
	let stateFilter = $state(ANY);
	let range = $state('0');
	let mine = $state(false);
	let rows = $state<ExecutionRow[] | null>(null);
	let next = $state<string | null | undefined>(undefined);
	let platform = $state<string | null>(null);
	// Read again with each filter or page: the grant can be revoked while the page is open.
	let reason = $state<ExecutionList['reason'] | undefined>(undefined);
	let loading = $state(false);
	let failure = $state<string | null>(null);

	const shown = $derived(rows ?? first?.executions ?? []);
	const more = $derived(next === undefined ? (first?.next_page_token ?? null) : next);
	const served = $derived(platform ?? first?.platform ?? '');
	const notGranted = $derived(
		(reason === undefined ? first?.reason : reason) === 'platform_not_granted'
	);
	const filtered = $derived(stateFilter !== ANY || range !== '0' || mine);

	const STATE_OPTIONS = [
		{ value: ANY, label: 'All states' },
		...STATES.map((s) => ({ value: s, label: stateLabel(s) }))
	];

	// ---- Filters: chips in the view bar, chosen in the palette's Filter level ----------------

	const palette = getPalette();
	function filter(change: () => void) {
		change();
		void read(null);
	}
	const choices =
		(
			id: string,
			label: string,
			options: readonly { value: string; label: string }[],
			chosen: () => string,
			choose: (value: string) => void
		): (() => Level) =>
		() => ({
			id: `runs-filter-${id}`,
			label,
			items: () =>
				options.map((o) => ({
					id: o.value,
					label: o.label,
					group: label,
					checked: chosen() === o.value,
					run: () => filter(() => choose(o.value))
				}))
		});
	const stateLevel = choices(
		'state',
		'State',
		STATE_OPTIONS,
		() => stateFilter,
		(v) => (stateFilter = v)
	);
	const rangeLevel = choices(
		'accepted',
		'Accepted',
		RANGES,
		() => range,
		(v) => (range = v)
	);
	const filterLevel = (): Level => ({
		id: 'runs-filter',
		label: 'Filter',
		items: () => [
			{ id: 'state', label: 'State', group: 'Filter', icon: 'activity', level: stateLevel },
			{ id: 'accepted', label: 'Accepted', group: 'Filter', icon: 'calendar', level: rangeLevel },
			{
				id: 'mine',
				label: 'Only my runs',
				group: 'Filter',
				icon: 'user',
				checked: mine,
				toggle: () => filter(() => (mine = !mine))
			}
		]
	});
	const chips = $derived<ViewFilter[]>([
		...(stateFilter === ANY
			? []
			: [
					{
						id: 'state',
						field: 'State',
						value: stateLabel(stateFilter),
						onedit: () => palette.show(stateLevel()),
						onremove: () => filter(() => (stateFilter = ANY))
					}
				]),
		...(range === '0'
			? []
			: [
					{
						id: 'accepted',
						field: 'Accepted',
						op: 'in',
						value: (RANGES.find((r) => r.value === range)?.label ?? '').toLowerCase(),
						onedit: () => palette.show(rangeLevel()),
						onremove: () => filter(() => (range = '0'))
					}
				]),
		...(mine
			? [
					{
						id: 'mine',
						field: 'Submitter',
						value: 'Me',
						onremove: () => filter(() => (mine = false))
					}
				]
			: [])
	]);
	pageActions(
		() => `${label} runs`,
		() => [
			{
				id: 'only-mine',
				label: 'Only my runs',
				icon: 'user',
				keywords: ['filter', 'mine'],
				checked: mine,
				run: () => filter(() => (mine = !mine))
			}
		]
	);

	/** The newest read: an earlier one that lands after it is for filters no longer chosen. */
	let latest = 0;

	async function read(page: string | null) {
		const id = ++latest;
		loading = true;
		failure = null;
		try {
			const answer = await get<ExecutionList>(
				path +
					listQuery({
						limit: PAGE_SIZE,
						state: stateFilter === ANY ? undefined : stateFilter,
						mine,
						since: since(range),
						page
					})
			);
			if (id !== latest) return;
			rows = page ? [...shown, ...answer.executions] : answer.executions;
			next = answer.next_page_token;
			platform = answer.platform;
			reason = answer.reason;
		} catch (error) {
			if (id === latest) failure = describe(error);
		} finally {
			if (id === latest) loading = false;
		}
	}

	/** What names a run: its function, else its job's name. */
	const nameOf = (r: ExecutionRow) => {
		const name = r.function?.qualname || r.resources.job_name || '';
		return r.kind === 'batch' ? `Batch job${name && ` · ${name}`}` : name;
	};
	const idOf = (r: ExecutionRow) => r.execution_id.slice(0, 12);

	const COLUMNS: Column<ExecutionRow>[] = [
		{ id: 'id', label: 'Run', minWidth: 160, cell: runCell },
		{ id: 'state', label: 'State', width: 150, cell: stateCell },
		{ id: 'created', label: 'Accepted', from: 'sm', width: 140, cell: createdCell },
		{ id: 'elapsed', label: 'Duration', align: 'end', from: 'md', format: (r) => elapsed(r) },
		{ id: 'owner', label: 'Submitter', from: 'lg', width: 140, cell: ownerCell },
		{ id: 'shape', label: 'Resources', from: 'lg', minWidth: 170, cell: shapeCell },
		{ id: 'job', label: 'Slurm job', align: 'end', from: 'lg', cell: jobCell }
	];
</script>

<!-- The function is the label; the short id follows it, where there's room for both. -->
{#snippet runCell(r: ExecutionRow)}
	{@const name = nameOf(r)}
	{#if name}
		<span class="min-w-0 truncate font-medium" data-cell-hint>{name}</span>
	{/if}
	<span
		class={[
			'flex-none font-mono text-small',
			name && 'ml-2 hidden text-muted-foreground @min-[30rem]:inline'
		]}>{idOf(r)}</span
	>
	<CopyButton
		text={r.execution_id}
		label="Copy run ID {r.execution_id}"
		size="icon-xs"
		class="ml-0.5 flex-none"
	/>
{/snippet}

{#snippet stateCell(r: ExecutionRow)}
	{@const label = stateLabel(r.state, r.cancel_requested)}
	<span class="flex min-w-0" {@attach hint(r.error_kind ?? (r.cancel_requested ? label : null))}>
		<StateMark state={toneOf(r.state)} {label} />
	</span>
	<!-- Why the run failed, as text: the hint needs a pointer, and the row's link covers it. -->
	{#if r.error_kind}<span class="sr-only">({r.error_kind})</span>{/if}
{/snippet}

{#snippet createdCell(r: ExecutionRow)}
	<time datetime={r.created_at ?? undefined} {@attach hint(when(r.created_at))}>
		{short(r.created_at)}
	</time>
{/snippet}

{#snippet ownerCell(r: ExecutionRow)}
	{@const who = submitter(r)}
	{#if !r.mine && r.owner?.ci?.request_id}
		<a
			class="min-w-0 truncate underline-offset-4 hover:underline"
			data-cell-hint
			href={resolve('/projects/[id]/ci-access/[rid]', {
				id: data.id,
				rid: r.owner.ci.request_id
			})}>{who}</a
		>
	{:else}
		<span class="min-w-0 truncate" data-cell-hint>{who}</span>
	{/if}
{/snippet}

{#snippet shapeCell(r: ExecutionRow)}
	<ResourcesCell resources={r.resources} />
{/snippet}

{#snippet jobCell(r: ExecutionRow)}
	<span class="font-mono text-small">{r.slurm_job_id ?? '—'}</span>
{/snippet}

{#if notGranted}
	<Page title="Runs" {breadcrumbs}>
		<EmptyState
			icon="server"
			title="Not set up to run here"
			description="The operator hasn’t granted this project {served
				? `the ${served} platform`
				: 'this Nest’s platform'}."
		/>
	</Page>
{:else if data.first && !data.first.ok}
	<Unavailable why={data.first.why} title="Runs" {breadcrumbs} />
{:else if data.unavailable}
	<Page title="Runs" {breadcrumbs}>
		<EmptyState
			icon="database"
			title="Runs aren’t recorded here"
			description="The operator can turn on run history"
		/>
	</Page>
{:else}
	<Page title="Runs" {breadcrumbs} wide>
		{#snippet toolbar()}
			<ViewBar
				filters={chips}
				onfilter={() => palette.show(filterLevel())}
				onclear={() =>
					filter(() => {
						stateFilter = ANY;
						range = '0';
						mine = false;
					})}
				count={more ? undefined : `${shown.length} ${shown.length === 1 ? 'run' : 'runs'}`}
			/>
		{/snippet}

		{#if failure}
			<Notice tone="bad" class="mb-4">{failure}</Notice>
		{/if}

		{#if shown.length === 0 && !filtered && !loading && !failure}
			<EmptyState icon="terminal" title="No runs yet">
				<p class="text-center text-body text-muted-foreground">
					Call <code class="font-mono text-small">.remote()</code> on a
					<code class="font-mono text-small">@nest.remote</code> function
				</p>
			</EmptyState>
		{:else}
			<div aria-busy={loading}>
				<Table
					label="Runs"
					columns={COLUMNS}
					rows={shown}
					key={(r) => r.execution_id}
					href={(r) =>
						resolve('/projects/[id]/executions/[eid]', { id: data.id, eid: r.execution_id })}
					rowLabel={(r) => [nameOf(r), idOf(r)].filter(Boolean).join(' ')}
				>
					{#snippet empty()}
						<EmptyState title="No runs match these filters" class="py-4" />
					{/snippet}
				</Table>
				{#if more}
					<div class="pt-3">
						<Button size="sm" pending={loading} onclick={() => read(more ?? null)}>Show more</Button
						>
					</div>
				{/if}
			</div>
		{/if}
	</Page>
{/if}
