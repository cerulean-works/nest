<script lang="ts">
	import {
		Button,
		CopyButton,
		EmptyState,
		hint,
		Icon,
		Input,
		Label,
		Select,
		StateMark
	} from '@cerulean-works/ui';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { untrack } from 'svelte';
	import { ApiError, get, q, type Shell } from '#lib/api.ts';
	import FilterToggle from '#lib/components/executions/FilterToggle.svelte';
	import ResourcesCell from '#lib/components/executions/ResourcesCell.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import {
		elapsed,
		filtersToUrl,
		isFiltered,
		listQuery,
		localToIso,
		NO_FILTERS,
		PAGE_SIZE,
		ranges,
		STATES,
		stateLabel,
		submitter,
		toneOf,
		type ExecutionList,
		type ExecutionRow,
		type Filters,
		type State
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

	/**
	 * The filters chosen while the listing for them is still being read; null once the page
	 * brings its own. The controls answer at once, then follow the page URL (a shared link,
	 * Back) whenever it changes under them.
	 */
	let chosen = $state<Filters | null>(null);
	const filters = $derived(chosen ?? data.filters);
	const filtered = $derived(isFiltered(filters));

	/** The first page, as it came with the page; null when it couldn't be read. */
	const base = $derived(data.first?.ok ? data.first.value : null);
	/** What tells one listing from another: its filters and the `now` that fixed its range. */
	const key = $derived(listQuery(data.filters, data.now));

	/** Why a read gave no listing: the server's error code, and what it says in words. */
	type Failure = { code: string | null; text: string };

	/** A page read in place: the further pages of `for`, the first page they continue. */
	interface Read {
		/** The listing's key: further pages belong to the page shown only while it is the same. */
		for: string;
		rows: ExecutionRow[];
		next: string | null;
		platform: string;
		reason: ExecutionList['reason'];
		failure: Failure | null;
		loading: boolean;
	}
	let read = $state<Read | null>(null);
	/** The read that belongs to the page shown; one asked for by an earlier page's filters is left alone. */
	const mine = $derived(read && read.for === key ? read : null);

	const shown = $derived(mine?.rows ?? base?.executions ?? []);
	const more = $derived(mine ? mine.next : (base?.next_page_token ?? null));
	const served = $derived(mine?.platform ?? base?.platform ?? '');
	const notGranted = $derived((mine?.reason ?? base?.reason) === 'platform_not_granted');
	/** Why nothing could be read: the first page's own reason, else a further page's. */
	const failed = $derived(data.failure ?? mine?.failure ?? null);
	const loading = $derived(mine?.loading ?? false);

	async function showMore() {
		const page = base;
		if (!page || loading) return;
		const token = more;
		read = {
			for: key,
			rows: shown,
			next: token,
			platform: page.platform,
			reason: page.reason,
			failure: null,
			loading: true
		};
		// The token is only for the filters, and the `now` that fixed their range, it was made for.
		let answer: { value: ExecutionList | null; failure: Failure | null };
		try {
			answer = {
				value: await get<ExecutionList>(
					path + listQuery({ ...data.filters, limit: PAGE_SIZE, page: token }, data.now)
				),
				failure: null
			};
		} catch (error) {
			answer = {
				value: null,
				failure: { code: error instanceof ApiError ? error.code : null, text: describe(error) }
			};
		}
		// Chosen since, or the page was opened for other filters: that listing is not this one.
		if (read?.for !== key) return;
		read = {
			...read,
			rows: answer.value ? [...shown, ...answer.value.executions] : shown,
			next: answer.value ? answer.value.next_page_token : token,
			platform: answer.value?.platform ?? page.platform,
			reason: answer.value?.reason ?? page.reason,
			failure: answer.failure,
			loading: false
		};
	}

	/**
	 * Opens the listing for `change` over the filters shown. A choice adds a history entry; typing,
	 * which repeats, replaces the current one.
	 */
	function choose(change: Partial<Filters>, replace = false) {
		clearTimeout(timer);
		const next = { ...filters, q: typed, ...change };
		const query = filtersToUrl(next).toString();
		sent = next.q;
		// Against what was last asked for, which may still be loading: undoing that choice has to
		// navigate too, or its listing lands over this one.
		if (query === filtersToUrl(filters).toString()) return;
		chosen = next;
		void goto(
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- the query carries the filters
			`${resolve('/projects/[id]/executions', { id: data.id })}${query ? `?${query}` : ''}`,
			{ replace: replace, reset: false }
		);
	}

	/** Clears every filter, the search term too. */
	function clearAll() {
		typed = '';
		choose(NO_FILTERS);
	}

	/** What is typed in the search box. It follows the page URL once the search is not typing ahead of it. */
	let typed = $state('');
	/** The term last asked for from the search box: the page URL's own, until it differs from this. */
	let sent = '';
	let timer: ReturnType<typeof setTimeout> | undefined;

	// The page brings the filters of its URL: the controls follow them from now on.
	$effect(() => {
		const q = data.filters.q;
		untrack(() => {
			chosen = null;
			if (q !== sent) {
				sent = q;
				typed = q;
			}
		});
	});

	// A search still waiting for typing to pause is dropped with the page it was typed on: it
	// would bring the reader back to the listing they left.
	const projectId = $derived(data.id);
	$effect(() => {
		void projectId;
		return () => clearTimeout(timer);
	});

	/** Searches for a term now, in the current history entry's place. */
	function search(term: string) {
		choose({ q: term }, true);
	}

	/** Searches once typing pauses. */
	function paused() {
		clearTimeout(timer);
		timer = setTimeout(() => search(typed), 300);
	}

	/** Whether an input method is composing in the search box: its keys and interim text are not a search. */
	let composing = false;

	/** A key in the search box: Enter searches now, Escape clears the term. */
	function pressed(event: KeyboardEvent) {
		// The key that ends a composition is not a search either.
		if (composing || event.isComposing) return;
		if (event.key === 'Enter') {
			event.preventDefault();
			search(typed);
		} else if (event.key === 'Escape' && typed !== '') {
			event.preventDefault();
			typed = '';
			search('');
		}
	}

	const STATE_OPTIONS = STATES.map((s) => ({ value: s, label: stateLabel(s) }));
	const RANGES = ranges();
	/** What the range control shows: the chosen range, or Custom for bounds that reached the page URL. */
	const rangeLabel = $derived(
		RANGES.find((r) => r.value === filters.range)?.label ?? m.usage_range_custom()
	);

	/** The time range in words: "last 7 days", or a custom one's bounds. */
	function rangeWords(f: Filters): string {
		if (f.range !== 'custom')
			return RANGES.find((r) => r.value === f.range)?.label.toLocaleLowerCase() ?? '';
		const from = f.from === '' ? '' : when(localToIso(f.from));
		const to = f.to === '' ? '' : when(localToIso(f.to));
		if (from && to) return m.exec_list_filter_between({ from, to });
		if (from) return m.exec_list_filter_from({ from });
		return to ? m.exec_list_filter_to({ to }) : m.usage_range_custom().toLocaleLowerCase();
	}

	/** The filters chosen, in words: "failed, cancelled, last 7 days, your runs". */
	const filterWords = $derived.by(() => {
		const states = filters.states.map((s) => stateLabel(s).toLocaleLowerCase());
		return [
			states.join(m.exec_list_filter_join()),
			rangeWords(filters),
			filters.mine && m.exec_list_filter_mine(),
			filters.submitter && m.exec_list_filter_submitter({ submitter: filters.submitter }),
			filters.partition && m.exec_list_filter_partition({ partition: filters.partition })
		]
			.filter(Boolean)
			.join(m.exec_list_filter_join());
	});

	/** What no run matched: the term searched for and the filters chosen. */
	const searched = $derived.by(() => {
		const term = filters.q.trim();
		return [
			term && m.exec_list_searched_term({ term }),
			filterWords && m.exec_list_searched_filters({ filters: filterWords })
		]
			.filter(Boolean)
			.join(' ');
	});

	/** What names a run: its function, else its job's name. */
	const nameOf = (r: ExecutionRow) => {
		const name = r.function?.qualname || r.resources.job_name || '';
		if (r.kind !== 'batch') return name;
		return name ? m.exec_list_batch_job_named({ name }) : m.exec_list_batch_job();
	};
	const idOf = (r: ExecutionRow) => r.execution_id.slice(0, 12);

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

<!-- The function is the label; the short id follows it, where there's room for both. A search by
     a job ID can match an earlier attempt than the latest one: the row says so. -->
{#snippet runCell(r: ExecutionRow)}
	{@const name = nameOf(r)}
	{@const earlier = r.attempt !== null && r.matched_attempt > 0 && r.matched_attempt < r.attempt}
	<span class="flex min-w-0 flex-col">
		<span class="flex min-w-0 flex-wrap items-center">
			{#if name}
				<span class="min-w-0 truncate font-medium" data-cell-hint>{name}</span>
			{/if}
			<span
				class={[
					'flex-none font-mono text-small',
					name && 'ml-2 hidden text-muted-foreground @min-[30rem]:inline'
				]}>{idOf(r)}</span
			>
		</span>
		{#if earlier}
			<span class="min-w-0 truncate text-small text-muted-foreground" data-cell-hint
				>{m.exec_list_matched_attempt({
					matched: String(r.matched_attempt),
					latest: String(r.attempt)
				})}</span
			>
		{/if}
	</span>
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
{:else if data.failure?.code === 'executions_unavailable'}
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
			<div class="relative min-w-0 flex-1">
				<Label for="executions-search" class="sr-only">{m.exec_list_search_label()}</Label>
				<Icon
					name="search"
					size="sm"
					class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
				/>
				<Input
					id="executions-search"
					type="search"
					autocomplete="off"
					spellcheck="false"
					placeholder={m.exec_list_search_placeholder()}
					class="h-7 max-w-sm pl-8"
					bind:value={typed}
					oninput={() => {
						if (!composing) paused();
					}}
					oncompositionstart={() => (composing = true)}
					oncompositionend={() => {
						composing = false;
						paused();
					}}
					onkeydown={pressed}
				/>
			</div>
			{#if filtered}
				<Button size="bar" variant="quiet" icon="x" class="ml-auto" onclick={clearAll}
					>{m.exec_list_clear_all()}</Button
				>
			{/if}
		{/snippet}

		<div class="mb-4 flex flex-wrap items-center gap-1">
			<Select.Root
				type="multiple"
				bind:value={() => filters.states, (v) => choose({ states: v as State[] })}
				items={STATE_OPTIONS}
			>
				<Select.Trigger
					variant="quiet"
					size="bar"
					class="max-w-48"
					aria-label={m.exec_list_col_state()}
					placeholder={m.exec_list_all_states()}
				/>
				<Select.Content>
					{#each STATE_OPTIONS as s (s.value)}<Select.Item value={s.value} label={s.label} />{/each}
				</Select.Content>
			</Select.Root>
			<Select.Root
				type="single"
				bind:value={() => filters.range, (v) => choose({ range: v })}
				items={[...RANGES]}
			>
				<!-- The chosen range is drawn here, so one that only the page URL names is said too. -->
				<Select.Trigger variant="quiet" size="bar" aria-label={m.exec_list_col_accepted()}
					>{rangeLabel}</Select.Trigger
				>
				<Select.Content>
					{#each RANGES as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
				</Select.Content>
			</Select.Root>
			<FilterToggle bind:pressed={() => filters.mine, (on) => choose({ mine: on })}>
				{m.exec_list_only_mine()}
			</FilterToggle>
		</div>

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

		<!-- Said as it lands, once. A read that failed is never shown as a listing with nothing in it. -->
		<div role="status">
			{#if failed}
				{#if failed.code === 'listing_timeout'}
					<Notice tone="warn" class="mb-4">{m.exec_list_timeout()}</Notice>
				{:else if shown.length > 0}
					<Notice tone="bad" class="mb-4">{failed.text}</Notice>
				{:else}
					<EmptyState
						icon="unplug"
						tone="error"
						title={m.exec_list_failed_title()}
						description={failed.text}
					/>
				{/if}
			{/if}
		</div>

		{#if !failed && shown.length === 0 && !filtered}
			<EmptyState icon="terminal" title={m.exec_list_empty_title()}>
				<p class="text-center text-body text-muted-foreground">
					<Rich
						message={m.exec_list_empty}
						code={{ remote: '.remote()', submit: '.submit()', decorator: '@nest.remote' }}
					/>
				</p>
			</EmptyState>
		{:else if !failed || shown.length > 0}
			<div aria-busy={loading || chosen !== null}>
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
						<!-- No run matched: say what was searched for, and offer to widen it again. -->
						<EmptyState
							icon="search"
							title={m.exec_list_no_match()}
							description={searched}
							class="py-4"
						>
							{#snippet actions()}
								<Button variant="link" onclick={clearAll}>{m.exec_list_clear_filters()}</Button>
							{/snippet}
						</EmptyState>
					{/snippet}
				</Table>
				<div class="flex items-center gap-3 pt-3">
					{#if more}
						<Button size="sm" pending={loading} onclick={() => void showMore()}
							>{m.common_show_more()}</Button
						>
					{/if}
					<span class="text-small text-muted-foreground"
						>{filtered
							? m.exec_list_shown_filtered({ count: String(shown.length), filters: filterWords })
							: m.exec_list_shown({ count: String(shown.length) })}</span
					>
				</div>
			</div>
		{/if}
	</Page>
{/if}
