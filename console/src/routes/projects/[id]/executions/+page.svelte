<script lang="ts">
	import { Button, CopyButton, EmptyState, hint, Select, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import FilterToggle from '#lib/components/executions/FilterToggle.svelte';
	import ResourcesCell from '#lib/components/executions/ResourcesCell.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import {
		elapsed,
		listQuery,
		PAGE_SIZE,
		ranges,
		since,
		STATES,
		stateLabel,
		submitter,
		toneOf,
		type ExecutionList,
		type ExecutionRow
	} from '#lib/executions.ts';
	import { describe, short, when } from '#lib/messages.ts';
	import Rich from '#lib/components/Rich.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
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

	const STATE_OPTIONS = [
		{ value: ANY, label: m.exec_list_all_states() },
		...STATES.map((s) => ({ value: s, label: stateLabel(s) }))
	];
	const RANGES = ranges();

	/** What names a run: its function, else its job's name. */
	const nameOf = (r: ExecutionRow) => {
		const name = r.function?.qualname || r.resources.job_name || '';
		if (r.kind !== 'batch') return name;
		return name ? m.exec_list_batch_job_named({ name }) : m.exec_list_batch_job();
	};
	const idOf = (r: ExecutionRow) => r.execution_id.slice(0, 12);

	/** The filters chosen, in words: "Failed, last 7 days, your runs". */
	const filters = () =>
		[
			stateFilter !== ANY && stateLabel(stateFilter),
			range !== '0' && RANGES.find((x) => x.value === range)?.label.toLocaleLowerCase(),
			mine && m.exec_list_filter_mine()
		]
			.filter(Boolean)
			.join(m.exec_list_filter_join());

	const COLUMNS: Column<ExecutionRow>[] = [
		{ id: 'id', label: m.exec_list_col_execution(), minWidth: 160, cell: runCell },
		{ id: 'state', label: m.exec_list_col_state(), width: 150, cell: stateCell },
		{ id: 'created', label: m.exec_list_col_accepted(), from: 'sm', width: 140, cell: createdCell },
		{
			id: 'elapsed',
			label: m.exec_list_col_duration(),
			align: 'end',
			from: 'md',
			format: (r) => elapsed(r)
		},
		{ id: 'owner', label: m.exec_list_col_submitter(), from: 'lg', width: 140, cell: ownerCell },
		{ id: 'shape', label: m.exec_list_col_resources(), from: 'lg', minWidth: 170, cell: shapeCell },
		{ id: 'job', label: m.exec_list_col_job(), align: 'end', from: 'lg', cell: jobCell }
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
		label={m.exec_list_copy_id({ id: r.execution_id })}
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
	<Page title={m.exec_title()} {breadcrumbs}>
		<EmptyState
			icon="server"
			title={m.exec_list_not_granted_title()}
			description={served
				? m.exec_list_not_granted({ platform: served })
				: m.exec_list_not_granted_unnamed()}
		/>
	</Page>
{:else if data.first && !data.first.ok}
	<Unavailable why={data.first.why} title={m.exec_title()} {breadcrumbs} />
{:else if data.unavailable}
	<Page title={m.exec_title()} {breadcrumbs}>
		<EmptyState
			icon="database"
			title={m.exec_no_registry_title()}
			description={m.exec_no_registry_operator()}
		/>
	</Page>
{:else}
	<Page title={m.exec_title()} {breadcrumbs} wide>
		{#snippet toolbar()}
			<Select.Root
				type="single"
				bind:value={
					() => stateFilter,
					(v) => {
						stateFilter = v;
						void read(null);
					}
				}
				items={STATE_OPTIONS}
			>
				<Select.Trigger variant="quiet" size="bar" aria-label={m.exec_list_col_state()} />
				<Select.Content>
					{#each STATE_OPTIONS as o (o.value)}<Select.Item value={o.value} label={o.label} />{/each}
				</Select.Content>
			</Select.Root>
			<Select.Root
				type="single"
				bind:value={
					() => range,
					(v) => {
						range = v;
						void read(null);
					}
				}
				items={[...RANGES]}
			>
				<Select.Trigger variant="quiet" size="bar" aria-label={m.exec_list_col_accepted()} />
				<Select.Content>
					{#each RANGES as o (o.value)}<Select.Item value={o.value} label={o.label} />{/each}
				</Select.Content>
			</Select.Root>
			<FilterToggle
				bind:pressed={
					() => mine,
					(on) => {
						mine = on;
						void read(null);
					}
				}
			>
				{m.exec_list_only_mine()}
			</FilterToggle>
		{/snippet}

		<p class="mb-4 max-w-2xl text-body text-muted-foreground">
			{#if served}
				<Rich
					message={m.exec_list_intro_on}
					code={{ platform: served }}
					codeClass="font-medium"
					as="span"
				/>
			{:else}
				{m.exec_list_intro()}
			{/if}
		</p>

		{#if failure}
			<Notice tone="bad" class="mb-4">{failure}</Notice>
		{/if}

		{#if shown.length === 0 && !filtered && !loading && !failure}
			<EmptyState icon="terminal" title={m.exec_list_empty_title()}>
				<p class="text-center text-body text-muted-foreground">
					<Rich
						message={m.exec_list_empty}
						code={{ remote: '.remote()', submit: '.submit()', decorator: '@nest.remote' }}
					/>
				</p>
			</EmptyState>
		{:else}
			<div aria-busy={loading}>
				<Table
					label={m.exec_title()}
					columns={COLUMNS}
					rows={shown}
					key={(r) => r.execution_id}
					href={(r) =>
						resolve('/projects/[id]/executions/[eid]', { id: data.id, eid: r.execution_id })}
					rowLabel={(r) => [nameOf(r), idOf(r)].filter(Boolean).join(' ')}
				>
					{#snippet empty()}
						<EmptyState title={m.exec_list_no_match()} class="py-4" />
					{/snippet}
				</Table>
				<div class="flex items-center gap-3 pt-3">
					{#if more}
						<Button size="sm" pending={loading} onclick={() => read(more ?? null)}
							>{m.common_show_more()}</Button
						>
					{/if}
					<span class="text-small text-muted-foreground"
						>{filtered
							? m.exec_list_shown_filtered({ count: String(shown.length), filters: filters() })
							: m.exec_list_shown({ count: String(shown.length) })}</span
					>
				</div>
			</div>
		{/if}
	</Page>
{/if}
