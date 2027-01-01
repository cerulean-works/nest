<script lang="ts">
	import {
		Button,
		ConfirmDialog,
		CopyBlock,
		CopyButton,
		EmptyState,
		hint,
		Properties,
		Property,
		Section,
		StateMark,
		Tabs,
		type StateTone
	} from '@cerulean-works/ui';
	import { onDestroy, untrack } from 'svelte';
	import { invalidate, invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, get, post, q, SHELL, SignedOut, type Shell } from '#lib/api.ts';
	import { change } from '#lib/change.ts';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import ComputeNetworkNotice from '#lib/components/platform/ComputeNetworkNotice.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import {
		accessPeople,
		submissionSteps,
		bytes,
		cpuUse,
		elapsed,
		evidenceLabel,
		gpuUse,
		hidesNames,
		memoryUse,
		noLog,
		packageProgress,
		readExecution,
		rebuildText,
		refLabel,
		shape,
		span,
		stageText,
		stateLabel,
		submitter,
		toneOf,
		withInterconnectShape,
		type Attempt,
		type CancelOutcome,
		type ExecutionDetail,
		type ExecutionLog,
		type LogStream,
		type TimelineStep
	} from '#lib/executions.ts';
	import { WIDE_LABELS } from '#lib/facts.ts';
	import { gap } from '#lib/i18n.ts';
	import { describe, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import Rich from '#lib/components/Rich.svelte';
	import { Newest } from '#lib/newest.ts';
	import { m } from '#lib/paraglide/messages.js';
	import InterconnectPreflight from '#lib/components/executions/InterconnectPreflight.svelte';
	import LogText from '#lib/components/executions/LogText.svelte';
	import { logHighlight } from '#lib/log-view.svelte.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
	const breadcrumbs = $derived([
		{ label, href: resolve('/projects/[id]', { id: data.id }) },
		{ label: m.exec_title(), href: resolve('/projects/[id]/executions', { id: data.id }) }
	]);
	// Fixed for this page: the layout gives each run its own page, and leaving it drops every read
	// still on its way, so a late answer never shows in, or acts on, another run.
	const path = untrack(() => `/api/projects/${q(data.id)}/executions/${q(data.eid)}`);
	/**
	 * How long a read of the run or of a log may take. While one is on its way the run isn't
	 * polled, so one that never ends must not stop the polling for good. Longer than Nest itself
	 * waits for the HPC system (`NEST_SSH_TIMEOUT`, 60 seconds unless set).
	 */
	const READ_TIMEOUT_MS = 120_000;
	/** The reads of the run and of each of its logs: only the newest of each may change the page. */
	const newest = {
		run: new Newest(),
		output: new Newest(),
		worker: new Newest(),
		build: new Newest()
	};
	// A refresh is read in place: a failed one (a 429, Nest unreachable) keeps the run last
	// shown and its polling, and says why beside it.
	let fresh = $state<ExecutionDetail | null>(null);
	let refreshError = $state<string | null>(null);
	const detail = $derived(fresh ?? (data.detail?.ok ? data.detail.value : null));
	const run = $derived(detail?.execution ?? null);

	let cancelOpen = $state(false);
	let refreshing = $state(false);

	// The logs: each read on its own, so the page shows even when the HPC system can't be
	// reached. `output` is what the function printed, for its submitter and Project admins;
	// `worker`, the whole worker job log, is offered to Platform administrators with any
	// Project role, whether or not they may read the output, and the listener checks again.
	let stream = $state<LogStream>('output');
	let logs = $state<Record<LogStream, ExecutionLog | null>>({ output: null, worker: null });
	let logErrors = $state<Record<LogStream, string | null>>({ output: null, worker: null });
	let logLoading = $state<Record<LogStream, boolean>>({ output: false, worker: false });
	const hasLog = $derived(!!detail && detail.output.log === 'available');
	const readsOutput = $derived(hasLog && !!detail?.permissions.read_output);
	const readsWorker = $derived(hasLog && !!detail?.permissions.read_worker_log);
	// The worker and build log tabs are never left out silently: the page says what is missing,
	// as the routes name it.
	function platformLogsNote(reason: string): string {
		if (reason === 'platform_admin_required') return m.exec_detail_logs_admin_required();
		if (reason === 'role') return m.exec_detail_logs_role();
		if (reason === 'scope') return m.exec_detail_logs_scope();
		return m.exec_detail_logs_unavailable();
	}
	const reads = (which: LogStream) => (which === 'worker' ? readsWorker : readsOutput);
	const shown = $derived<LogStream>(readsWorker ? stream : 'output');
	const logAbout = $derived(
		shown === 'worker' ? m.exec_detail_worker_about() : m.exec_detail_output_about()
	);
	const resultLine = $derived(
		run?.outcome === 'raised' || run?.state === 'FAILED'
			? m.exec_detail_result_raised()
			: m.exec_detail_result_returned()
	);
	const log = $derived(logs[shown]);
	const logError = $derived(logErrors[shown]);

	async function readLog(which: LogStream) {
		const current = newest[which].start();
		logLoading[which] = true;
		try {
			const read = await get<ExecutionLog>(
				`${path}/logs?stream=${which}`,
				undefined,
				READ_TIMEOUT_MS
			);
			if (!current()) return;
			logs[which] = read;
			logErrors[which] = null;
		} catch (error) {
			if (!current()) return;
			logErrors[which] = describe(error);
		} finally {
			if (current()) logLoading[which] = false;
		}
	}

	/** Empties a log, for a new read: one still on its way brings nothing back. */
	function clearLog(which: LogStream) {
		newest[which].drop();
		logs[which] = null;
		logErrors[which] = null;
		logLoading[which] = false;
	}

	// The environment build log: platform administrators only, read when its tab opens.
	let buildShown = $state(false);
	// One tab bar for every log the caller may read: Output, Worker log, Environment build log.
	const logTab = $derived<LogStream | 'build'>(
		buildShown && !!detail?.permissions.build_log ? 'build' : shown
	);
	function pickLog(value: string) {
		buildShown = value === 'build';
		if (!buildShown) stream = value === 'worker' ? 'worker' : 'output';
	}
	let buildLog = $state<ExecutionLog | null>(null);
	let buildLogError = $state<string | null>(null);
	// The log on show, as read: what Copy gives (escape sequences included), like the download.
	// Nothing while the page shows a failure or another sentence in its place.
	const logText = $derived.by(() => {
		if (logTab === 'build') return (readsBuildLog && !buildLogError ? buildLog : null)?.text ?? '';
		return (reads(shown) && !logError ? log : null)?.text ?? '';
	});
	let buildLogLoading = $state(false);
	const latestBuild = $derived(detail?.attempts.at(-1)?.environment_build ?? null);
	// Only the latest attempt's environment: an earlier one's no longer matters.
	const rebuild = $derived(detail?.attempts.at(-1)?.rebuild_notice ?? null);
	let allNames = $state(false);
	const readsBuildLog = $derived(
		!!detail && detail.permissions.build_log && latestBuild?.source === 'build'
	);

	let searchOpen = $state(false);
	let searchToggle = $state<HTMLButtonElement | null>(null);

	function closeSearch() {
		searchOpen = false;
		searchToggle?.focus();
	}

	// Search belongs to the loaded window on show: another stream or tab, or an empty log, closes
	// it, so no query or match from another window lingers.
	let searchTab = '';
	$effect(() => {
		if (logTab !== searchTab) {
			searchTab = logTab;
			searchOpen = false;
		}
	});
	$effect(() => {
		if (!logText) searchOpen = false;
	});

	async function readBuildLog() {
		const current = newest.build.start();
		buildLogLoading = true;
		try {
			const read = await get<ExecutionLog>(`${path}/build-log`, undefined, READ_TIMEOUT_MS);
			if (!current()) return;
			buildLog = read;
			buildLogError = null;
		} catch (error) {
			if (!current()) return;
			buildLogError = describe(error);
		} finally {
			if (current()) buildLogLoading = false;
		}
	}

	/** Empties the build log, as `clearLog` does the others. */
	function clearBuildLog() {
		newest.build.drop();
		buildLog = null;
		buildLogError = null;
		buildLogLoading = false;
	}

	/** Cancels the run, then reads the page and the logs again: what was read before is out of date. */
	async function cancel() {
		await change(
			async () => {
				const outcome = await post<CancelOutcome>(`${path}/cancel`);
				newest.run.drop();
				refreshing = false;
				fresh = null;
				return outcome;
			},
			(r) =>
				(Object.hasOwn(CANCELLED, r.outcome) ? CANCELLED[r.outcome] : m.exec_detail_cancel_sent)()
		);
		// Emptied once the page has the new state: each log is read again when it is shown, the one
		// on show at once. Nothing from before the cancellation is left, also if that read fails.
		clearLog('output');
		clearLog('worker');
		clearBuildLog();
	}

	async function refresh() {
		const current = newest.run.start();
		refreshing = true;
		try {
			try {
				const read = withInterconnectShape(await readExecution(path, undefined, READ_TIMEOUT_MS));
				if (!current()) return;
				fresh = read;
				refreshError = null;
			} catch (error) {
				if (!current()) return;
				// Only a passing failure keeps the run last read. A session that ended
				// reads the shell again (sign-in); lost access reads the page again, which
				// then shows it as gone.
				if (error instanceof SignedOut) {
					await invalidate(SHELL);
					return;
				}
				if (error instanceof ApiError && [403, 404, 410].includes(error.status)) {
					fresh = null;
					clearLog('output');
					clearLog('worker');
					clearBuildLog();
					await invalidateAll();
					return;
				}
				refreshError = describe(error);
			}
			// Decided once: the reader may open another tab while a log is being read. A log not on
			// show is read again when it is next shown.
			if (logTab !== 'build') clearBuildLog();
			else if (readsBuildLog) await readBuildLog();
			if (current() && reads(shown)) {
				clearLog(shown === 'output' ? 'worker' : 'output');
				await readLog(shown);
			}
		} finally {
			if (current()) refreshing = false;
		}
	}

	$effect(() => {
		const which = shown;
		if (reads(which) && logs[which] === null && !logLoading[which] && logErrors[which] === null)
			readLog(which);
	});
	$effect(() => {
		if (
			readsBuildLog &&
			logTab === 'build' &&
			buildLog === null &&
			!buildLogLoading &&
			buildLogError === null
		)
			readBuildLog();
	});

	// A live run is polled every 10 seconds while the page is open and shown; never once final.
	let timer: ReturnType<typeof setInterval> | undefined;
	$effect(() => {
		clearInterval(timer);
		if (run && !run.terminal)
			timer = setInterval(() => {
				if (document.visibilityState === 'visible' && !refreshing) refresh();
			}, 10_000);
		return () => clearInterval(timer);
	});
	onDestroy(() => {
		for (const read of Object.values(newest)) read.drop();
		clearInterval(timer);
	});

	const CANCELLED: Record<string, () => string> = {
		CANCELLED: m.exec_detail_cancelled,
		CANCEL_REQUESTED: m.exec_detail_cancel_requested,
		ALREADY_FINAL: m.exec_detail_already_final
	};

	function kindOf(): string {
		if (!run) return '';
		if (run.kind === 'batch') return m.exec_detail_kind_batch();
		return run.detached ? m.exec_detail_kind_detached() : m.exec_detail_kind_blocking();
	}

	/** A step's words, with Slurm's own state after them when it reported one. */
	const withSlurm = (text: string, state: string | null) =>
		state ? m.exec_step_slurm({ text, state }) : text;

	/** An attempt's recorded evidence, in order: only what Nest wrote down, nothing inferred. */
	function steps(a: Attempt): TimelineStep[] {
		const out: TimelineStep[] = submissionSteps(a);
		if (a.state === 'UNKNOWN')
			out.push({
				at: a.finished_at,
				text: m.exec_step_unknown(),
				tone: 'preempting'
			});
		else if (['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(a.state))
			out.push({
				at: a.finished_at,
				text: withSlurm(stateLabel(a.state), a.slurm_state),
				tone: toneOf(a.state)
			});
		else
			out.push({
				at: null,
				text: withSlurm(stateLabel(a.state) + (a.stage ? ` · ${stageText(a)}` : ''), a.slurm_state),
				tone: toneOf(a.state)
			});
		return out;
	}

	// i18n-ignore: Python and shell, the same in every language
	const readResult = (id: string) => `import nest\nvalue = nest.Execution.attach("${id}").result()`;
	// i18n-ignore: a shell command
	const logsCommand = (worker: boolean) => `nest execution logs${worker ? ' --worker' : ''}`;

	const DOT: Record<StateTone, string> = {
		finished: 'bg-state-finished',
		preempting: 'bg-state-preempting',
		failed: 'bg-state-failed',
		idle: 'bg-state-idle',
		running: 'bg-state-running'
	};
	const CODE = 'font-mono text-small';
</script>

{#if data.detail && !data.detail.ok}
	<Unavailable
		why={data.detail.why}
		title={m.exec_execution()}
		breadcrumbs={breadcrumbs.slice(0, 1)}
	/>
{:else if data.unavailable || !detail || !run}
	<Page title={m.exec_execution()} {breadcrumbs}>
		<EmptyState
			icon="database"
			title={m.exec_no_registry_title()}
			description={m.exec_no_registry()}
		/>
	</Page>
{:else}
	<Page title={m.exec_execution_id_title({ id: run.execution_id.slice(0, 12) })} {breadcrumbs}>
		{#snippet badges()}
			<StateMark state={toneOf(run.state)} label={stateLabel(run.state, run.cancel_requested)} />
		{/snippet}
		{#snippet actions()}
			<Button size="bar" variant="quiet" icon="refresh-cw" pending={refreshing} onclick={refresh}
				><span class="max-sm:sr-only">{m.common_refresh()}</span></Button
			>
			{#if detail.permissions.cancel}
				<Button
					size="bar"
					variant="quiet"
					class="text-destructive hover:text-destructive"
					onclick={() => (cancelOpen = true)}>{m.exec_detail_cancel_run()}</Button
				>
			{/if}
		{/snippet}

		{#if refreshError}
			<Notice tone="warn" class="mb-4">{m.exec_detail_refresh_failed({ why: refreshError })}</Notice
			>
		{/if}
		<ComputeNetworkNotice computeNetwork={detail.compute_network} class="mb-4" />
		{#if rebuild}
			<Notice tone="warn" class="mb-4">
				<p id="rebuild-notice" class="[overflow-wrap:anywhere]" data-testid="rebuild-notice">
					{rebuildText(rebuild, allNames)}
				</p>
				{#if hidesNames(rebuild)}
					<Button
						size="xs"
						class="mt-2"
						aria-expanded={allNames}
						aria-controls="rebuild-notice"
						onclick={() => (allNames = !allNames)}
						>{allNames ? m.exec_rebuild_show_fewer() : m.exec_rebuild_show_all()}</Button
					>
				{/if}
			</Notice>
		{/if}
		{#if run.state === 'UNKNOWN'}
			<Notice tone="warn" class="mb-4">{m.exec_detail_unknown_notice()}</Notice>
		{/if}

		<Properties label={m.exec_detail_summary()} class={WIDE_LABELS}>
			<Property label={m.exec_detail_id()} mono>
				<span class="min-w-0 break-all">{run.execution_id}</span>
				<CopyButton text={run.execution_id} label={m.exec_detail_copy_id()} size="icon-xs" />
			</Property>
			<Property label={m.exec_detail_state()}>
				<StateMark state={toneOf(run.state)} label={stateLabel(run.state, run.cancel_requested)} />
				{#if run.stage}
					{@const progress = packageProgress(run.package_download)}
					<span class="text-muted-foreground tabular-nums" data-testid="run-stage"
						>· {stageText(run)}{progress && ` · ${progress}`}</span
					>
				{/if}
				<span class="w-full text-small text-muted-foreground">
					{evidenceLabel(run.evidence)}
				</span>
			</Property>
			{#if run.error_kind}
				<Property label={m.exec_detail_error()}>
					<span class={CODE}>{run.error_kind}</span>
					{#if run.error_message}
						<span class="w-full min-w-0 break-words whitespace-pre-wrap">{run.error_message}</span>
					{/if}
					{#if run.failure_hint}
						<span
							class="w-full min-w-0 break-words text-muted-foreground"
							data-testid="failure-hint">{run.failure_hint}</span
						>
					{/if}
				</Property>
			{/if}
			{#if latestBuild?.state === 'failed' && latestBuild.log_tail}
				<Property label={m.exec_detail_build_log()} stack>
					{@render output(latestBuild.log_tail, m.exec_detail_build_tail_name(), 'max-h-80')}
					<span class="text-small text-muted-foreground">{m.exec_detail_build_tail()}</span>
				</Property>
			{/if}
			{#if run.exit_code !== null}
				<Property label={m.exec_detail_exit_code()}>
					{run.exit_signal
						? m.exec_detail_exit_signal({
								code: String(run.exit_code),
								signal: String(run.exit_signal)
							})
						: run.exit_code}
					{#if run.outcome}
						<span class="text-muted-foreground">
							{run.outcome === 'raised' ? m.exec_detail_raised() : m.exec_detail_returned()}
						</span>
					{/if}
				</Property>
			{/if}
			<Property label={m.exec_detail_submitter()}>
				{#if !run.mine && run.owner?.ci}
					{@const ci = run.owner.ci}
					{#if ci.request_id}
						<a
							class="text-link underline-offset-4 hover:underline"
							href={resolve('/projects/[id]/ci-access/[rid]', { id: data.id, rid: ci.request_id })}
							>{submitter(run)}</a
						>
					{:else}
						{submitter(run)}
					{/if}
					<span class="w-full text-small break-words text-muted-foreground"
						>{[
							refLabel(ci.ref),
							ci.run_id ? m.exec_ci_run({ id: ci.run_id }) : '',
							ci.sha ? m.exec_ci_commit({ sha: ci.sha.slice(0, 12) }) : ''
						]
							.filter(Boolean)
							.join(' · ')}</span
					>
					{#if accessPeople(ci)}
						<span class="w-full text-small text-muted-foreground">{accessPeople(ci)}</span>
					{/if}
				{:else}
					{submitter(run)}
				{/if}
			</Property>
			<Property label={m.exec_detail_kind()} value={kindOf()} />
			{#if run.kind === 'execution'}
				{#if run.function}
					<Property label={m.exec_detail_function()} mono>
						<span class="min-w-0 break-all"
							>{run.function.qualname}<span class="text-muted-foreground"
								>{` · ${run.function.module}`}</span
							></span
						>
					</Property>
				{:else}
					<Property label={m.exec_detail_function()}
						>{@render missing(m.exec_detail_not_recorded())}</Property
					>
				{/if}
				<Property label={m.exec_detail_python()}>
					{#if run.python_version}{run.python_version}{:else}{@render missing(
							m.exec_detail_not_recorded()
						)}{/if}
				</Property>
			{/if}
			{#if run.resources.job_name}
				<Property label={m.exec_detail_job_name()} mono>
					<span class="min-w-0 break-all">{run.resources.job_name}</span>
				</Property>
			{/if}
			<Property label={m.exec_detail_resources()}>
				{shape(run.resources)}
				{#if run.resources.time}
					<span class="text-muted-foreground"
						>{m.exec_detail_walltime({ time: run.resources.time })}</span
					>
				{/if}
				{#if run.resources.memory}
					<span class="text-muted-foreground"
						>{m.exec_detail_memory_req({ memory: run.resources.memory })}</span
					>
				{/if}
			</Property>
			<Property label={m.exec_detail_accepted()} value={when(run.created_at)} />
			<Property label={m.exec_detail_job_recorded()} value={when(run.submitted_at)} />
			<Property label={m.exec_detail_finished()} value={when(run.finished_at)} />
			<Property label={m.exec_detail_duration()}>
				{elapsed(run)}
				<span class="text-muted-foreground">{m.exec_detail_duration_note()}</span>
			</Property>
			<Property label={m.exec_detail_slurm_job()}>
				{#if run.slurm_job_id}<span class={CODE}>{run.slurm_job_id}</span>{:else}{@render missing(
						m.exec_detail_none_yet()
					)}{/if}
				{#if run.slurm_state}<span class="text-muted-foreground">· {run.slurm_state}</span>{/if}
			</Property>
		</Properties>

		<Section title={m.exec_detail_timeline()} id="timeline-h">
			{#each detail.attempts as a (a.attempt)}
				<div class="mb-4 last:mb-0">
					{#if detail.attempts.length > 1}
						<h3 class="mb-2 text-body font-medium">
							{m.exec_detail_attempt({ n: String(a.attempt) })}
						</h3>
					{/if}
					<ol
						class="grid gap-1.5 text-body"
						aria-label={m.exec_detail_attempt_timeline({ n: String(a.attempt) })}
					>
						{#each steps(a) as s, i (i)}
							<li
								class="grid grid-cols-[0.75rem_1fr] items-baseline gap-2 sm:grid-cols-[0.75rem_11rem_1fr]"
							>
								<span
									class={['size-1.5 -translate-y-px rounded-full', DOT[s.tone]]}
									aria-hidden="true"
								></span>
								<span class="hidden text-muted-foreground tabular-nums sm:inline">{when(s.at)}</span
								>
								<span class="min-w-0 break-words"
									>{s.text}<span class="text-muted-foreground sm:hidden"
										>{s.at ? ` · ${when(s.at)}` : ''}</span
									></span
								>
							</li>
						{/each}
					</ol>
					{#if a.error_kind && a.attempt !== run.attempt}
						<p class="mt-1 font-mono text-small text-muted-foreground">{a.error_kind}</p>
					{/if}
				</div>
			{:else}
				<p class="text-body text-muted-foreground">{m.exec_detail_no_attempt()}</p>
			{/each}
		</Section>

		<InterconnectPreflight attempts={detail.attempts} />

		{#if detail.attempts.length && run.terminal && run.slurm_job_id !== null}
			{@const acct = detail.attempts[detail.attempts.length - 1].accounting}
			<Section title={m.exec_detail_accounting()} id="accounting-h">
				{#if !acct}
					<p class="text-body text-muted-foreground">{m.exec_detail_accounting_none()}</p>
				{:else if acct.status === 'pending'}
					<p class="text-body text-muted-foreground" aria-live="polite">
						{m.exec_detail_accounting_pending()}
					</p>
				{:else if acct.status === 'unavailable'}
					<Notice tone="warn">{m.exec_detail_accounting_unavailable()}</Notice>
				{:else}
					<Properties label={m.exec_detail_accounting()} class={WIDE_LABELS}>
						<Property label={m.exec_detail_queue_wait()}>
							{#if acct.queue_wait_seconds === null}{@render missing(
									m.exec_detail_not_reported()
								)}{:else}{span(acct.queue_wait_seconds * 1000)}{/if}
						</Property>
						<Property label={m.exec_detail_run_time()}>
							{#if acct.elapsed_seconds === null}{@render missing(
									m.exec_detail_not_reported()
								)}{:else}{span(acct.elapsed_seconds * 1000)}{/if}
						</Property>
						<Property label={m.exec_detail_exit_code()}>
							{#if acct.exit_code}<span class={CODE}>{acct.exit_code}</span>{:else}{@render missing(
									m.exec_detail_not_reported()
								)}{/if}
							{#if acct.slurm_state}<span class="text-muted-foreground">· {acct.slurm_state}</span
								>{/if}
						</Property>
						<Property label={m.exec_detail_cpus()} value={cpuUse(acct)} />
						<Property label={m.exec_detail_gpus()} value={gpuUse(acct)} />
						<Property label={m.exec_detail_memory()} value={memoryUse(acct)} />
						<Property label={m.exec_detail_nodes()}>
							{#if acct.node_list}<span class="min-w-0 font-mono text-small break-all"
									>{acct.node_list}</span
								>{:else}{@render missing(m.exec_detail_not_reported())}{/if}
						</Property>
					</Properties>
				{/if}
			</Section>
		{/if}

		{#if detail.attempts.length}
			{@const a = detail.attempts[detail.attempts.length - 1]}
			<Section title={m.exec_detail_environment_runtime()} id="identity-h">
				<Properties class={WIDE_LABELS}>
					<Property label={m.exec_detail_environment()} mono={!!a.environment_digest}>
						{#if a.environment_digest}<span class="min-w-0 break-all">{a.environment_digest}</span
							>{:else}{@render missing(m.exec_detail_environment_none())}{/if}
					</Property>
					<Property label={m.exec_detail_source()} mono={!!a.source_digest}>
						{#if a.source_digest}<span class="min-w-0 break-all">{a.source_digest}</span
							>{:else}{@render missing(m.exec_detail_none_sent())}{/if}
					</Property>
					<Property label={m.exec_detail_runtime_image()} mono={!!a.runtime_digest}>
						{#if a.runtime_digest}<span class="min-w-0 break-all">{a.runtime_digest}</span
							>{:else}{@render missing(m.exec_detail_not_recorded())}{/if}
					</Property>
					<Property label={m.exec_detail_worker_protocol()}>
						{#if a.worker_protocol}{a.worker_protocol}{:else}{@render missing(
								m.exec_detail_not_recorded()
							)}{/if}
					</Property>
					{#if a.nodes.length}
						<Property label={m.exec_detail_nodes()} mono>
							<span class="min-w-0 break-all">{a.nodes.join(', ')}</span>
						</Property>
					{/if}
				</Properties>
			</Section>
		{/if}

		<Section title={m.exec_detail_output()} id="output-h">
			{#if !detail.permissions.read_output && !readsWorker && !detail.permissions.build_log}
				<Notice>{m.exec_detail_output_restricted()}</Notice>
			{:else}
				{#if detail.permissions.read_output}
					<h3 class="mb-2 text-body font-medium">{m.exec_detail_result()}</h3>
					<div class="mb-6 text-body">
						{#if detail.output.result === 'available'}
							<p class="mb-2">
								{resultLine}{gap(resultLine)}<span class="text-muted-foreground"
									>{m.exec_detail_result_never_opened()}</span
								>
							</p>
							<CopyBlock label={m.exec_detail_result_copy()} text={readResult(run.execution_id)} />
						{:else if detail.output.result === 'pending'}
							<p class="text-muted-foreground">{m.exec_detail_result_pending()}</p>
						{:else}
							<p class="text-muted-foreground">
								{run.kind === 'batch'
									? m.exec_detail_result_none_batch()
									: m.exec_detail_result_none()}
							</p>
						{/if}
					</div>
				{/if}

				<div class="mb-3 flex items-center gap-2 border-b border-divider">
					{#if readsWorker || detail.permissions.build_log}
						<!-- Narrow, the tabs scroll in their own box; the page never does. -->
						<Tabs.Root
							bind:value={() => logTab, pickLog}
							class="min-w-0 flex-1 overflow-x-auto overflow-y-hidden"
						>
							<Tabs.List aria-label={m.exec_detail_logs()}>
								<Tabs.Trigger value="output">{m.exec_detail_tab_output()}</Tabs.Trigger>
								{#if readsWorker}
									<Tabs.Trigger value="worker">{m.exec_detail_tab_worker()}</Tabs.Trigger>
								{/if}
								{#if detail.permissions.build_log}
									<Tabs.Trigger value="build">{m.exec_detail_tab_build()}</Tabs.Trigger>
								{/if}
							</Tabs.List>
						</Tabs.Root>
					{:else}
						<h3 class="flex h-9 flex-1 items-center text-body font-medium">
							{m.exec_detail_tab_output()}
						</h3>
					{/if}
					{#if logText}
						<Button
							bind:ref={searchToggle}
							size="icon-bar"
							variant={searchOpen ? 'quiet-on' : 'quiet'}
							icon="search"
							aria-label={m.exec_detail_search()}
							aria-expanded={searchOpen}
							onclick={() => (searchOpen = !searchOpen)}
							{@attach hint(m.exec_detail_search())}
						/>
						<label class="flex items-center gap-1.5 text-small text-muted-foreground">
							<input
								type="checkbox"
								checked={logHighlight.on}
								onchange={(e) => logHighlight.set(e.currentTarget.checked)}
							/>
							<span class="max-sm:sr-only">{m.exec_detail_highlight()}</span>
						</label>
						<CopyButton text={logText} label={m.exec_detail_copy_log()} size="icon-xs" />
					{/if}
					{#if logTab !== 'build' && log?.status === 'available'}
						{@render download(
							`${path}/logs?stream=${shown}&download=1`,
							`execution-${run.execution_id}-${shown}.log`,
							shown === 'worker' ? m.exec_detail_download_worker() : m.exec_detail_download_output()
						)}
					{:else if logTab === 'build' && buildLog?.status === 'available'}
						{@render download(
							`${path}/build-log?download=1`,
							`execution-${run.execution_id}-build.log`,
							m.exec_detail_download_build()
						)}
					{/if}
				</div>
				{#if logTab === 'build'}
					{@render envLog()}
				{:else if shown === 'output' && !detail.permissions.read_output}
					<Notice>{m.exec_detail_output_restricted()}</Notice>
				{:else if detail.output.log === 'batch'}
					<p class="text-body text-muted-foreground">{m.error_execution_no_log()}</p>
				{:else if logError}
					<Notice tone="bad">{logError}</Notice>
				{:else if !log}
					<p class="text-body text-muted-foreground" aria-live="polite">
						{shown === 'worker' ? m.exec_detail_reading_worker() : m.exec_detail_reading_output()}
					</p>
				{:else if log.status !== 'available'}
					<p class="text-body text-muted-foreground">{noLog(log, readsWorker)}</p>
				{:else}
					{#if shown === 'output' && log.rank !== null}
						<p class="mb-2 text-small text-muted-foreground">
							<Rich
								message={m.exec_detail_rank}
								values={{ rank: String(log.rank) }}
								code={{ command: 'nest execution logs --rank N' }}
								codeClass="font-mono"
							/>
						</p>
					{/if}
					{#if log.truncated}
						<p class="mb-2 text-small text-muted-foreground">
							<Rich
								message={m.exec_detail_truncated}
								values={{ shown: bytes(log.size - log.offset), size: bytes(log.size) }}
								code={{
									command: logsCommand(shown === 'worker')
								}}
								codeClass="font-mono"
							/>
						</p>
					{/if}
					{#if log.text}
						{@render output(
							log.text,
							shown === 'worker' ? m.exec_detail_worker_log() : m.exec_detail_function_output(),
							'max-h-128',
							shown === 'worker',
							true
						)}
					{:else}
						<p class="text-body text-muted-foreground">
							{shown === 'worker' ? m.exec_detail_worker_empty() : m.exec_detail_output_empty()}
						</p>
					{/if}
					<p class="mt-2 text-small text-muted-foreground">
						{logAbout}{gap(logAbout)}{m.exec_detail_secrets()}
					</p>
				{/if}
			{/if}
			{#if hasLog && detail.permissions.platform_logs_refused}
				<p class="mt-3 text-small text-muted-foreground" data-testid="platform-logs-note">
					{platformLogsNote(detail.permissions.platform_logs_refused)}
				</p>
			{/if}
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={cancelOpen}
		title={m.exec_detail_cancel_title()}
		description={m.exec_detail_cancel_description({
			job: run.slurm_job_id === null ? m.exec_detail_cancel_no_job() : String(run.slurm_job_id)
		})}
		confirmLabel={m.exec_detail_cancel_run()}
		cancelLabel={m.exec_detail_keep_running()}
		danger
		onconfirm={cancel}
	/>
{/if}

{#snippet missing(text: string)}
	<span class="text-muted-foreground">{text}</span>
{/snippet}

<!-- Text, never markup: LogText renders text nodes and classes only. -->
{#snippet output(
	text: string,
	name: string,
	height = 'max-h-128',
	platform = false,
	searchable = false
)}
	<LogText
		{text}
		{name}
		{height}
		{platform}
		{searchable}
		searchOpen={searchable && searchOpen}
		source={logTab}
		onsearchclose={closeSearch}
	/>
{/snippet}

<!-- The listener's own file download, not a Console page. -->
{#snippet download(href: string, file: string, label: string)}
	<Button size="bar" variant="quiet" icon="download" {href} download={file}>
		<span class="max-sm:sr-only">{label}</span>
	</Button>
{/snippet}

{#snippet envLog()}
	<p class="mb-2 text-small text-muted-foreground">{m.exec_detail_build_about()}</p>
	{#if !readsBuildLog}
		<p class="text-body text-muted-foreground">
			{latestBuild?.source === 'cache_hit'
				? m.exec_detail_build_cache_hit()
				: m.exec_detail_build_none()}
		</p>
	{:else if buildLogError}
		<Notice tone="bad">{buildLogError}</Notice>
	{:else if !buildLog}
		<p class="text-body text-muted-foreground" aria-live="polite">
			{m.exec_detail_reading_build()}
		</p>
	{:else if buildLog.status !== 'available'}
		<p class="text-body text-muted-foreground">{noLog(buildLog)}</p>
	{:else}
		{#if buildLog.truncated}
			<p class="mb-2 text-small text-muted-foreground">
				{m.exec_detail_truncated_build({
					shown: bytes(buildLog.size - buildLog.offset),
					size: bytes(buildLog.size)
				})}
			</p>
		{/if}
		{#if buildLog.text}
			{@render output(buildLog.text, m.exec_detail_tab_build(), 'max-h-128', false, true)}
		{:else}
			<p class="text-body text-muted-foreground">{m.exec_detail_log_empty()}</p>
		{/if}
		<p class="mt-2 text-small text-muted-foreground">{m.exec_detail_secrets_build()}</p>
	{/if}
{/snippet}
