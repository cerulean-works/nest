<script lang="ts">
	import {
		Button,
		CopyButton,
		EmptyState,
		FormError,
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
		boundIso,
		localToIso,
		NO_FILTERS,
		PAGE_SIZE,
		ranges,
		reversed,
		STATES,
		stateLabel,
		submitter,
		timeZone,
		toneOf,
		unusable,
		blocked,
		URL_FILTERS,
		type UrlFilter,
		type ExecutionList,
		type ExecutionRow,
		type Filters,
		type State
	} from '#lib/executions.ts';
	import { describe, short, when } from '#lib/messages.ts';
	import Rich from '#lib/components/Rich.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf } from '#lib/projects.ts';
	import { getLocale } from '#lib/i18n.ts';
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

	/** Why a read gave no listing: the server's error code, and what it says in words. */
	type Failure = { code: string | null; text: string };

	/** The further pages read in place, and the read of the next one. */
	interface Read {
		/** The first page they continue: they belong to the page shown only while it is this one. */
		of: ExecutionList;
		rows: ExecutionRow[];
		next: string | null;
		platform: string;
		reason: ExecutionList['reason'];
		failure: Failure | null;
		loading: boolean;
	}
	// Raw, so that a read, and the first page it continues, can be told from others by identity.
	let read = $state.raw<Read | null>(null);
	/** The read that belongs to the page shown; one that continues an earlier page is left alone. */
	const mine = $derived(read && read.of === base ? read : null);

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
		const rows = shown;
		const asked: Read = {
			of: page,
			rows,
			next: token,
			platform: page.platform,
			reason: page.reason,
			failure: null,
			loading: true
		};
		read = asked;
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
		// Another read has begun: this answer isn't its own. (`mine` leaves one alone that continues
		// a first page no longer shown.)
		if (read !== asked) return;
		read = {
			...asked,
			rows: answer.value ? [...rows, ...answer.value.executions] : rows,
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
		// Every typed field goes along: the timer one of them was waiting on is gone.
		const next = {
			...filters,
			q: typed,
			partition: typedPartition,
			gpu_type: typedGpuType,
			environment_digest: typedDigest,
			...change
		};
		// A filter given a new value is no longer the one that couldn't be used.
		const invalid = { ...next.invalid };
		if (next.q !== filters.q) delete invalid.q;
		if (next.partition !== filters.partition) delete invalid.partition;
		if (next.gpu_type !== filters.gpu_type) delete invalid.gpu_type;
		if (next.environment_digest !== filters.environment_digest) delete invalid.environment_digest;
		if ('states' in change) delete invalid.state;
		if ('mine' in change) delete invalid.mine;
		if ('submitter' in change) delete invalid.submitter;
		if ('range' in change) {
			delete invalid.range;
			// A preset has its own times.
			if (change.range !== 'custom') {
				delete invalid.from;
				delete invalid.to;
			}
		}
		next.invalid = invalid;
		const query = filtersToUrl(next).toString();
		sent = next.q;
		sentPartition = next.partition;
		sentGpuType = next.gpu_type;
		sentDigest = next.environment_digest;
		// Against what was last asked for, which may still be loading: undoing that choice has to
		// navigate too, or its listing lands over this one.
		if (query === filtersToUrl(filters).toString()) return;
		chosenAt = Date.now();
		chosen = next;
		void goto(
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- the query carries the filters
			`${resolve('/projects/[id]/executions', { id: data.id })}${query ? `?${query}` : ''}`,
			{ replace: replace, reset: false }
		);
	}

	/** Clears every filter, the search term and the typed fields too. */
	function clearAll() {
		typed = '';
		typedPartition = '';
		typedGpuType = '';
		typedDigest = '';
		from = to = sentFrom = sentTo = '';
		choose({ ...NO_FILTERS, exact: undefined, invalid: undefined });
	}

	/** The fields that are typed into: search, partition, GPU type and environment digest. */
	type Field = 'q' | 'partition' | 'gpu_type' | 'environment_digest';

	/** What is typed in the search box. It follows the page URL once the search is not typing ahead of it. */
	let typed = $state('');
	/** What is typed in the partition field, likewise. */
	let typedPartition = $state('');
	/** What is typed in the GPU type field, likewise. */
	let typedGpuType = $state('');
	/** What is typed in the environment digest field, likewise. */
	let typedDigest = $state('');
	/** The term and the other typed fields last asked for: the page URL's own, until each differs from them. */
	let sent = '';
	let sentPartition = '';
	let sentGpuType = '';
	let sentDigest = '';
	let timer: ReturnType<typeof setTimeout> | undefined;

	/** The bounds typed in the custom range's fields. Each follows the page URL once that bound is not typing ahead of it. */
	let from = $state('');
	let to = $state('');
	/** The bounds last asked for from those fields: the page URL's own, until each differs from them. */
	let sentFrom = '';
	let sentTo = '';
	/** When a bound was last typed. A listing read that began before then carries older bounds. */
	let typedAt = 0;
	/** When a filter choice was last sent. A listing read that began before then carries older filters. */
	let chosenAt = 0;

	// The page brings the filters of its URL: the controls follow them from now on.
	$effect(() => {
		const f = data.filters;
		const now = data.now;
		untrack(() => {
			// A read still on its way from before a bound was typed or a filter chosen was asked for
			// other filters (Back, a shared link and a newer choice began reading after it): it
			// doesn't replace the controls or the choice being shown.
			if (now < typedAt || now < chosenAt) return;
			chosen = null;
			if (f.q !== sent) {
				sent = f.q;
				typed = f.q;
			}
			if (f.partition !== sentPartition) {
				sentPartition = f.partition;
				typedPartition = f.partition;
			}
			if (f.gpu_type !== sentGpuType) {
				sentGpuType = f.gpu_type;
				typedGpuType = f.gpu_type;
			}
			if (f.environment_digest !== sentDigest) {
				sentDigest = f.environment_digest;
				typedDigest = f.environment_digest;
			}
			// A field still holding what can't be used is emptied by a page that doesn't say so.
			const stale = (side: 'from' | 'to', held: string) =>
				held !== '' && !f.invalid?.[side] && !localToIso(held, side);
			if (f.from !== sentFrom || stale('from', from)) {
				sentFrom = f.from;
				from = f.from;
			}
			if (f.to !== sentTo || stale('to', to)) {
				sentTo = f.to;
				to = f.to;
			}
		});
	});

	// A search or a partition still waiting for typing to pause is dropped with the page it was
	// typed on: it would bring the reader back to the listing they left.
	const projectId = $derived(data.id);
	$effect(() => {
		void projectId;
		return () => clearTimeout(timer);
	});

	/** Searches for what is typed now, in the current history entry's place. */
	function search() {
		choose({}, true);
	}

	/** Searches once typing pauses. */
	function paused() {
		typing();
		clearTimeout(timer);
		timer = setTimeout(search, 300);
	}

	/** Whether an input method is composing in a field: its keys and interim text are not a search. */
	let composing = false;

	/** A key in a typed filter field: Enter searches now, Escape clears the field. */
	function pressed(event: KeyboardEvent, field: Field) {
		// The key that ends a composition is not a search either.
		if (composing || event.isComposing) return;
		if (event.key === 'Enter') {
			event.preventDefault();
			search();
		} else if (event.key === 'Escape') {
			if (field === 'q') {
				if (typed === '') return;
				typed = '';
			} else if (field === 'partition') {
				if (typedPartition === '') return;
				typedPartition = '';
			} else if (field === 'gpu_type') {
				if (typedGpuType === '') return;
				typedGpuType = '';
			} else {
				if (typedDigest === '') return;
				typedDigest = '';
			}
			event.preventDefault();
			search();
		}
	}

	const STATE_OPTIONS = STATES.map((s) => ({ value: s, label: stateLabel(s) }));
	const RANGES = ranges();
	/** The ranges offered, with Custom for bounds of the reader's own. */
	const RANGE_OPTIONS = [...RANGES, { value: 'custom', label: m.usage_range_custom() }];

	/** Whether the fields hold a start that isn't before its end. It is said beside them, and never asked for. */
	const backwards = $derived(reversed({ range: filters.range, from, to, exact: filters.exact }));

	/** A bound being typed, whole or not: from now on, the fields are ahead of what is being read. */
	function typing() {
		typedAt = Date.now();
	}

	/** Fields the reader has deleted from since their bound was last applied. */
	const emptied = { from: false, to: false };

	/**
	 * Applies the bounds once one is whole (the field's own `change`) or is left. A field that
	 * holds part of a time, or a date no calendar has, reads as empty to a script: it is marked
	 * invalid, never taken for no bound. Typing, which repeats, replaces the history entry.
	 */
	function bounded() {
		const exact = { ...filters.exact };
		const invalid = { ...filters.invalid };
		const next = { from: filters.from, to: filters.to };
		for (const side of ['from', 'to'] as const) {
			const value = side === 'from' ? from : to;
			const field = document.getElementById(`executions-${side}`) as HTMLInputElement | null;
			if (field?.validity.badInput || (value !== '' && !localToIso(value, side))) {
				invalid[side] = [value || 'invalid'];
				next[side] = '';
				delete exact[side];
				continue;
			}
			// An empty field that was never touched doesn't clear what a link named.
			if (invalid[side] !== undefined && value === '' && !emptied[side]) continue;
			delete invalid[side];
			emptied[side] = false;
			// A bound that was edited is what its field says from now on; the other stays as it was.
			if (value !== filters[side]) delete exact[side];
			next[side] = value;
		}
		const bad = invalid.from !== undefined || invalid.to !== undefined;
		// A time entered makes the range Custom: beside a preset it would go unused.
		const range = next.from !== '' || next.to !== '' ? 'custom' : filters.range;
		if (!bad && reversed({ range, ...next, exact })) return;
		sentFrom = next.from;
		sentTo = next.to;
		choose({ ...next, exact, invalid, ...(range !== filters.range && { range }) }, true);
	}

	/** A key in a bound's field: deleting is noted, and Enter applies what the field holds. */
	function inBound(event: KeyboardEvent, side: 'from' | 'to') {
		if (event.key === 'Backspace' || event.key === 'Delete') emptied[side] = true; // i18n-ignore: key names
		if (event.key === 'Enter') bounded();
	}

	/** Drops the filters that can't be used, at the reader's word. */
	function clearInvalid() {
		const bad = URL_FILTERS.filter((key) => filters.invalid?.[key] !== undefined);
		const next: Filters = { ...filters, invalid: undefined };
		if (bad.includes('q')) typed = next.q = '';
		if (bad.includes('partition')) typedPartition = next.partition = '';
		if (bad.includes('gpu_type')) typedGpuType = next.gpu_type = '';
		if (bad.includes('environment_digest')) typedDigest = next.environment_digest = '';
		if (bad.includes('state')) next.states = [];
		if (bad.includes('mine')) next.mine = false;
		if (bad.includes('submitter')) next.submitter = '';
		if (badFrom) from = sentFrom = next.from = '';
		if (badTo) to = sentTo = next.to = '';
		for (const side of ['from', 'to']) {
			const field = document.getElementById(`executions-${side}`) as HTMLInputElement | null;
			if (field?.validity.badInput) field.value = '';
		}
		choose(next, true);
	}

	const badFrom = $derived(unusable(filters, 'from'));
	const badTo = $derived(unusable(filters, 'to'));
	const bad = (key: UrlFilter) => filters.invalid?.[key] !== undefined;
	// Unusable as a whole: a range that doesn't exist, or a preset the URL gave a bound.
	const rangeUnread = $derived(
		bad('range') || (filters.range !== 'custom' && (bad('from') || bad('to')))
	);
	/** Said of each filter that can't be used. */
	const problems = $derived(
		[
			bad('q') && m.exec_list_bad_search(),
			bad('state') && m.exec_list_bad_state(),
			bad('range') && m.exec_list_bad_range(),
			badFrom &&
				(filters.range === 'custom'
					? m.exec_list_range_bad_start()
					: m.exec_list_range_unused_start()),
			badTo &&
				(filters.range === 'custom' ? m.exec_list_range_bad_end() : m.exec_list_range_unused_end()),
			bad('mine') && m.exec_list_bad_mine(),
			bad('submitter') && m.exec_list_bad_submitter(),
			bad('partition') && m.exec_list_bad_partition(),
			bad('gpu_type') && m.exec_list_bad_gpu_type(),
			bad('environment_digest') && m.exec_list_bad_environment_digest()
		].filter((p) => typeof p === 'string')
	);
	/** Nothing is read for these filters, so no result stands for them. */
	const unread = $derived(blocked(filters));
	/** What ties a control to the errors said below the row. */
	const marked = (wrong: boolean) =>
		wrong ? { 'aria-invalid': true, 'aria-describedby': 'executions-filter-errors' } : {};

	/** The members whose runs can be listed: the submitter menu's choices, or null when the page has none. */
	const SUBMITTERS = $derived.by(() => {
		const read = data.members;
		if (!read?.ok) return null;
		const option = (user_id: string, display_name: string | null) => ({
			value: user_id,
			label: display_name || user_id.slice(0, 12)
		});
		const options = read.value.members.map((member) => option(member.user_id, member.display_name));
		// A submitter only the page URL names (since removed from the Project) stays chosen, so it can be cleared.
		const chosenId = filters.submitter;
		if (chosenId !== '' && !options.some((o) => o.value === chosenId))
			options.push(option(chosenId, null));
		return options;
	});
	/** What the submitter menu shows for no submitter: an empty value is no choice there. */
	const ANY_SUBMITTER = 'any';

	/** A member's name as the listing says it: their display name, else the first 12 characters of their ID. */
	const submitterName = $derived(
		SUBMITTERS?.find((o) => o.value === filters.submitter)?.label ?? filters.submitter.slice(0, 12)
	);
	/** What the range control shows: the chosen range, or Custom for bounds that reached the page URL. */
	const rangeLabel = $derived(
		RANGES.find((r) => r.value === filters.range)?.label ?? m.usage_range_custom()
	);

	/** The time range in words: "last 7 days", or a custom one's bounds. */
	function rangeWords(f: Filters): string {
		// Every time is no filter.
		if (f.range === '0') return '';
		if (f.range !== 'custom')
			return RANGES.find((r) => r.value === f.range)?.label.toLocaleLowerCase() ?? '';
		const from = f.from === '' ? '' : when(boundIso(f, 'from'));
		const to = f.to === '' ? '' : when(boundIso(f, 'to'));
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
			filters.submitter && m.exec_list_filter_submitter({ submitter: submitterName }),
			filters.partition && m.exec_list_filter_partition({ partition: filters.partition }),
			filters.gpu_type && m.exec_list_filter_gpu_type({ gpu_type: filters.gpu_type }),
			filters.environment_digest &&
				m.exec_list_filter_environment_digest({ digest: filters.environment_digest })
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
			.join(getLocale().startsWith('zh') ? '' : ' ');
	});

	/** What names a run: its function, else its job's name. */
	const nameOf = (r: ExecutionRow) => {
		const name = r.function?.qualname || r.resources.job_name || '';
		if (r.kind !== 'batch') return name;
		return name ? m.exec_list_batch_job_named({ name }) : m.exec_list_batch_job();
	};
	const idOf = (r: ExecutionRow) => r.execution_id.slice(0, 12);
	const earlierOf = (r: ExecutionRow) =>
		r.attempt !== null && r.matched_attempt > 0 && r.matched_attempt < r.attempt;
	const matchedText = (r: ExecutionRow) =>
		m.exec_list_matched_attempt({ matched: String(r.matched_attempt), latest: String(r.attempt) });
	const jobText = (r: ExecutionRow) =>
		r.slurm_job_id === null ? '' : `${m.exec_list_col_job()} ${r.slurm_job_id}`;

	/** The table's own width, in px: under 480 the accepted column and inline ID are hidden. */
	let width = $state<number>();
	const narrow = $derived(width !== undefined && width < 480);
	const rowLabel = (r: ExecutionRow) => {
		const base = [nameOf(r), idOf(r)].filter(Boolean).join(' ');
		if (!narrow) return base;
		const at = r.created_at ? short(r.created_at) : '';
		return [base, at, jobText(r), earlierOf(r) ? matchedText(r) : ''].filter(Boolean).join(', ');
	};

	const COLUMNS = $derived<Column<ExecutionRow>[]>([
		{ id: 'id', label: m.exec_list_col_execution(), minWidth: 160, cell: runCell },
		{ id: 'state', label: m.exec_list_col_state(), width: narrow ? 100 : 150, cell: stateCell },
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
	]);
</script>

<!-- The function is the label; the short id follows it, where there's room for both. A search by
     a job ID can match an earlier attempt than the latest one: the row says so. -->
{#snippet runCell(r: ExecutionRow)}
	{@const name = nameOf(r)}
	{@const earlier = earlierOf(r)}
	{@const job = jobText(r)}
	<!-- Takes the cell on a phone, so every row's copy button sits on one edge. -->
	<span class={['flex min-w-0 flex-col', narrow && 'flex-1']}>
		<span class="flex min-w-0 flex-wrap items-center">
			{#if name}
				<span
					class={['min-w-0 font-medium', narrow ? 'wrap-anywhere whitespace-normal' : 'truncate']}
					data-cell-hint>{name}</span
				>
			{/if}
			<span
				class={[
					'flex-none font-mono text-small',
					name && 'ml-2 hidden text-muted-foreground @min-[30rem]:inline'
				]}>{idOf(r)}</span
			>
		</span>
		{#if narrow}
			<span class="flex flex-col text-small text-muted-foreground">
				<time class="whitespace-nowrap" datetime={r.created_at ?? undefined}
					>{short(r.created_at)}</time
				>
				{#if job}
					<span class="whitespace-nowrap">{job}</span>
				{:else if name}
					<span class="font-mono whitespace-nowrap">{idOf(r)}</span>
				{/if}
			</span>
		{/if}
		{#if earlier}
			<span
				class={[
					'min-w-0 text-small text-muted-foreground',
					narrow ? 'wrap-anywhere whitespace-normal' : 'truncate'
				]}
				data-cell-hint>{matchedText(r)}</span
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
		<StateMark
			state={toneOf(r.state)}
			{label}
			class={narrow ? '[&>span:last-child]:whitespace-normal' : undefined}
		/>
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
					aria-describedby={bad('q')
						? 'executions-search-hint executions-filter-errors'
						: 'executions-search-hint'}
					aria-invalid={bad('q')}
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
					onkeydown={(event) => pressed(event, 'q')}
				/>
			</div>
			{#if filtered}
				<Button size="bar" variant="quiet" icon="x" class="ml-auto" onclick={clearAll}
					>{m.exec_list_clear_all()}</Button
				>
			{/if}
		{/snippet}

		<!-- Below the toolbar, which is one line high, and there while the term is typed. -->
		<p id="executions-search-hint" class="mb-3 text-small text-muted-foreground">
			{m.exec_list_search_hint()}
		</p>

		<div class="mb-4 flex flex-wrap items-center gap-1">
			<Select.Root
				type="multiple"
				bind:value={() => filters.states, (v) => choose({ states: v as State[] })}
				items={STATE_OPTIONS}
			>
				<Select.Trigger
					variant="quiet"
					size="bar"
					class="max-w-48 text-foreground data-placeholder:text-foreground"
					aria-label={m.exec_list_col_state()}
					{...marked(bad('state'))}
				>
					<!-- Drawn here: the kit's placeholder is faint, and reads as a disabled control. -->
					{filters.states.map((s) => stateLabel(s)).join(', ') || m.exec_list_all_states()}
				</Select.Trigger>
				<Select.Content>
					{#each STATE_OPTIONS as s (s.value)}<Select.Item value={s.value} label={s.label} />{/each}
				</Select.Content>
			</Select.Root>
			<!-- A menu whose filter cannot be used has nothing selected, so that every choice is a change,
				also the one its label shows. -->
			<Select.Root
				type="single"
				bind:value={() => (rangeUnread ? '' : filters.range), (v) => choose({ range: v })}
				items={RANGE_OPTIONS}
			>
				<!-- The chosen range is drawn here, so one that only the page URL names is said too. -->
				<Select.Trigger
					variant="quiet"
					size="bar"
					aria-label={m.exec_list_col_accepted()}
					{...marked(bad('range'))}>{rangeLabel}</Select.Trigger
				>
				<Select.Content>
					{#each RANGE_OPTIONS as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
				</Select.Content>
			</Select.Root>
			{#if filters.range === 'custom' || badFrom || badTo}
				<!-- Custom bounds join the range menu only while Custom is chosen. -->
				<div class="flex flex-wrap items-center gap-1.5">
					<Label for="executions-from" class="sr-only">{m.exec_list_range_start()}</Label>
					<Input
						id="executions-from"
						type="datetime-local"
						class="h-7 w-56"
						bind:value={from}
						oninput={typing}
						onchange={bounded}
						onblur={bounded}
						onkeydown={(event) => inBound(event, 'from')}
						aria-invalid={backwards || badFrom}
						aria-describedby={badFrom
							? 'executions-filter-errors'
							: backwards
								? 'executions-range-note executions-filter-errors'
								: 'executions-range-note'}
					/>
					<span class="text-muted-foreground" aria-hidden="true">–</span>
					<Label for="executions-to" class="sr-only">{m.exec_list_range_end()}</Label>
					<Input
						id="executions-to"
						type="datetime-local"
						class="h-7 w-56"
						bind:value={to}
						oninput={typing}
						onchange={bounded}
						onblur={bounded}
						onkeydown={(event) => inBound(event, 'to')}
						aria-invalid={backwards || badTo}
						aria-describedby={badTo
							? 'executions-filter-errors'
							: backwards
								? 'executions-range-note executions-filter-errors'
								: 'executions-range-note'}
					/>
				</div>
			{/if}
			<FilterToggle
				bind:pressed={() => filters.mine, (on) => choose({ mine: on })}
				{...marked(bad('mine'))}
			>
				{m.exec_list_only_mine()}
			</FilterToggle>
			{#if SUBMITTERS !== null}
				<Select.Root
					type="single"
					bind:value={
						() => (filters.invalid?.submitter ? '' : filters.submitter || ANY_SUBMITTER),
						(v) => choose({ submitter: v === ANY_SUBMITTER ? '' : v })
					}
					items={SUBMITTERS}
				>
					<!-- The first choice clears the filter; the menu has no empty value, so it stands for one. -->
					<Select.Trigger
						variant="quiet"
						size="bar"
						class="max-w-48"
						aria-label={m.exec_list_col_submitter()}
						{...marked(bad('submitter'))}
					>
						{filters.submitter === '' ? m.exec_list_any_submitter() : submitterName}
					</Select.Trigger>
					<Select.Content>
						<Select.Item value={ANY_SUBMITTER} label={m.exec_list_any_submitter()} />
						{#each SUBMITTERS as s (s.value)}<Select.Item value={s.value} label={s.label} />{/each}
					</Select.Content>
				</Select.Root>
			{/if}
			<div class="flex min-w-0 items-center gap-1.5">
				<!-- Shown: once a name is typed, nothing else says which field this is. -->
				<Label for="executions-partition" class="text-small text-muted-foreground"
					>{m.exec_list_partition()}</Label
				>
				<Input
					id="executions-partition"
					{...marked(bad('partition'))}
					type="text"
					autocomplete="off"
					spellcheck="false"
					class="h-7 w-32"
					bind:value={typedPartition}
					oninput={() => {
						if (!composing) paused();
					}}
					oncompositionstart={() => (composing = true)}
					oncompositionend={() => {
						composing = false;
						paused();
					}}
					onkeydown={(event) => pressed(event, 'partition')}
				/>
			</div>
			<div class="flex min-w-0 flex-wrap items-center gap-1.5">
				<Label for="executions-gpu-type" class="text-small text-muted-foreground"
					>{m.exec_list_gpu_type()}</Label
				>
				<Input
					id="executions-gpu-type"
					{...marked(bad('gpu_type'))}
					type="text"
					autocomplete="off"
					spellcheck="false"
					class="h-7 w-32"
					placeholder={m.exec_list_gpu_type_placeholder()}
					bind:value={typedGpuType}
					oninput={() => {
						if (!composing) paused();
					}}
					oncompositionstart={() => (composing = true)}
					oncompositionend={() => {
						composing = false;
						paused();
					}}
					onkeydown={(event) => pressed(event, 'gpu_type')}
				/>
			</div>
			<div class="flex min-w-0 flex-wrap items-center gap-1.5">
				<Label for="executions-environment-digest" class="text-small text-muted-foreground"
					>{m.exec_list_environment_digest()}</Label
				>
				<Input
					id="executions-environment-digest"
					{...marked(bad('environment_digest'))}
					type="text"
					autocomplete="off"
					spellcheck="false"
					class="h-7 w-64 max-w-full"
					placeholder={m.exec_list_environment_digest_placeholder()}
					bind:value={typedDigest}
					oninput={() => {
						if (!composing) paused();
					}}
					oncompositionstart={() => (composing = true)}
					oncompositionend={() => {
						composing = false;
						paused();
					}}
					onkeydown={(event) => pressed(event, 'environment_digest')}
				/>
			</div>
		</div>

		<div class="-mt-2 mb-4 empty:hidden">
			{#if filters.range === 'custom'}
				<!-- Below the row, so it doesn't push the filters onto further lines. -->
				<p id="executions-range-note" class="text-small text-muted-foreground">
					{m.exec_list_range_zone({ zone: timeZone() })}
				</p>
			{/if}
			<div id="executions-filter-errors">
				<FormError
					error={problems.join(getLocale().startsWith('zh') ? '' : ' ') ||
						(backwards || reversed(filters) ? m.exec_list_range_reversed() : '')}
				/>
			</div>
			{#if problems.length > 0}
				<Button variant="link" onclick={clearInvalid}>{m.exec_list_clear_invalid()}</Button>
			{/if}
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

		<!-- With a filter that can't be used nothing was read, so nothing stands in for an answer. -->
		{#if unread}
			<!-- Said above, beside the filters. -->
		{:else if !failed && shown.length === 0 && !filtered}
			<EmptyState icon="terminal" title={m.exec_list_empty_title()}>
				<p class="text-center text-body text-muted-foreground">
					<Rich
						message={m.exec_list_empty}
						code={{ remote: '.remote()', submit: '.submit()', decorator: '@nest.remote' }}
					/>
				</p>
			</EmptyState>
		{:else if !failed || shown.length > 0}
			<div aria-busy={loading || chosen !== null} bind:clientWidth={width}>
				<Table
					label={m.exec_title()}
					columns={COLUMNS}
					rows={shown}
					key={(r) => r.execution_id}
					href={(r) =>
						resolve('/projects/[id]/executions/[eid]', { id: data.id, eid: r.execution_id })}
					{rowLabel}
					class={narrow
						? '[&_[data-keyrow]]:h-auto [&_[data-keyrow]]:min-h-8 [&_[data-keyrow]]:py-1.5 [&_[role=cell]]:px-2 [&_[role=columnheader]]:px-2'
						: undefined}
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
						>{filterWords
							? m.exec_list_shown_filtered({ count: String(shown.length), filters: filterWords })
							: m.exec_list_shown({ count: String(shown.length) })}</span
					>
				</div>
			</div>
		{/if}
	</Page>
{/if}
