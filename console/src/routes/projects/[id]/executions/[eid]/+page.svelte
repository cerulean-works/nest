<script lang="ts">
	import {
		Button,
		ConfirmDialog,
		CopyBlock,
		CopyButton,
		EmptyState,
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
		EVIDENCE,
		gpuUse,
		memoryUse,
		noLog,
		refLabel,
		shape,
		span,
		STAGES,
		stateLabel,
		submitter,
		toneOf,
		type Attempt,
		type CancelOutcome,
		type ExecutionDetail,
		type ExecutionLog,
		type LogStream,
		type TimelineStep
	} from '#lib/executions.ts';
	import { WIDE_LABELS } from '#lib/facts.ts';
	import { describe, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import LogText from '#lib/components/executions/LogText.svelte';
	import { logHighlight } from '#lib/log-view.svelte.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const breadcrumbs = $derived([
		{ label, href: resolve('/projects/[id]', { id: data.id }) },
		{ label: 'Executions', href: resolve('/projects/[id]/executions', { id: data.id }) }
	]);
	// Fixed for this page: the layout gives each run its own page, so an answer that arrives
	// after leaving it (`gone`) is dropped and never shows in, or acts on, another run.
	const path = untrack(() => `/api/projects/${q(data.id)}/executions/${q(data.eid)}`);
	let gone = false;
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
		if (reason === 'platform_admin_required')
			return 'The Worker log and Environment build log need the Platform administrator role, with a role in this Project or support access.';
		if (reason === 'role')
			return 'This run’s Worker log may hold its output or error text (its worker is older than protocol 7), so it is visible to the submitter and Project admins only.';
		if (reason === 'scope')
			return 'The Worker log and Environment build log need a session that may read sensitive logs; this one may not.';
		return 'The Worker log and Environment build log aren’t available to this session.';
	}
	const reads = (which: LogStream) => (which === 'worker' ? readsWorker : readsOutput);
	const shown = $derived<LogStream>(readsWorker ? stream : 'output');
	const log = $derived(logs[shown]);
	const logError = $derived(logErrors[shown]);

	async function readLog(which: LogStream) {
		logLoading[which] = true;
		try {
			const read = await get<ExecutionLog>(`${path}/logs?stream=${which}`);
			if (gone) return;
			logs[which] = read;
			logErrors[which] = null;
		} catch (error) {
			if (gone) return;
			logErrors[which] = describe(error);
		} finally {
			logLoading[which] = false;
		}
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
	// The log on show, as read: what Copy gives (escape sequences included), like the download.
	const logText = $derived(
		(logTab === 'build' ? buildLog : detail?.output.log === 'batch' ? null : log)?.text ?? ''
	);
	let buildLogError = $state<string | null>(null);
	let buildLogLoading = $state(false);
	const latestBuild = $derived(detail?.attempts.at(-1)?.environment_build ?? null);
	const readsBuildLog = $derived(
		!!detail && detail.permissions.build_log && latestBuild?.source === 'build'
	);

	async function readBuildLog() {
		buildLogLoading = true;
		try {
			const read = await get<ExecutionLog>(`${path}/build-log`);
			if (gone) return;
			buildLog = read;
			buildLogError = null;
		} catch (error) {
			if (gone) return;
			buildLogError = describe(error);
		} finally {
			buildLogLoading = false;
		}
	}

	async function refresh() {
		refreshing = true;
		try {
			try {
				const read = await get<ExecutionDetail>(path);
				if (gone) return;
				fresh = read;
				refreshError = null;
			} catch (error) {
				if (gone) return;
				// Only a passing failure keeps the run last read. A session that ended
				// reads the shell again (sign-in); lost access reads the page again, which
				// then shows it as gone.
				if (error instanceof SignedOut) {
					await invalidate(SHELL);
					return;
				}
				if (error instanceof ApiError && [403, 404, 410].includes(error.status)) {
					fresh = null;
					logs = { output: null, worker: null };
					buildLog = null;
					await invalidateAll();
					return;
				}
				refreshError = describe(error);
			}
			if (reads(shown) && !gone) {
				// The other log is read again when it is next shown.
				const other: LogStream = shown === 'output' ? 'worker' : 'output';
				logs[other] = null;
				logErrors[other] = null;
				await readLog(shown);
			}
			if (readsBuildLog && logTab === 'build' && !gone) await readBuildLog();
		} finally {
			refreshing = false;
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
		gone = true;
		clearInterval(timer);
	});

	const CANCELLED: Record<string, string> = {
		CANCELLED: 'Cancelled before it reached Slurm.',
		CANCEL_REQUESTED: 'Cancellation requested. The state changes once Slurm reports it.',
		ALREADY_FINAL: 'It had already finished; nothing was cancelled.'
	};

	function kindOf(): string {
		if (!run) return '';
		if (run.kind === 'batch') return 'Batch job';
		return run.detached ? 'Detached call (.submit())' : 'Blocking call (.remote())';
	}

	/** An attempt's recorded evidence, in order: only what Nest wrote down, nothing inferred. */
	function steps(a: Attempt): TimelineStep[] {
		const out: TimelineStep[] = submissionSteps(a);
		if (a.state === 'UNKNOWN')
			out.push({
				at: a.finished_at,
				text: 'Unknown: Slurm’s answer never arrived. Nest never resubmits it; an operator reconciles it.',
				tone: 'preempting'
			});
		else if (['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(a.state))
			out.push({
				at: a.finished_at,
				text: stateLabel(a.state) + (a.slurm_state ? ` (Slurm: ${a.slurm_state})` : ''),
				tone: toneOf(a.state)
			});
		else
			out.push({
				at: null,
				text:
					stateLabel(a.state) +
					(a.stage ? ` · ${STAGES[a.stage] ?? a.stage}` : '') +
					(a.slurm_state ? ` (Slurm: ${a.slurm_state})` : ''),
				tone: toneOf(a.state)
			});
		return out;
	}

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
	<Unavailable why={data.detail.why} title="Execution" breadcrumbs={breadcrumbs.slice(0, 1)} />
{:else if data.unavailable || !detail || !run}
	<Page title="Execution" {breadcrumbs}>
		<EmptyState
			icon="database"
			title="Executions aren’t recorded here"
			description="This Nest doesn’t keep an Execution Registry, so it has no execution history to show."
		/>
	</Page>
{:else}
	<Page title="Execution {run.execution_id.slice(0, 12)}" {breadcrumbs}>
		{#snippet badges()}
			<StateMark state={toneOf(run.state)} label={stateLabel(run.state, run.cancel_requested)} />
		{/snippet}
		{#snippet actions()}
			<Button size="bar" variant="quiet" icon="refresh-cw" pending={refreshing} onclick={refresh}
				><span class="max-sm:sr-only">Refresh</span></Button
			>
			{#if detail.permissions.cancel}
				<Button
					size="bar"
					variant="quiet"
					class="text-destructive hover:text-destructive"
					onclick={() => (cancelOpen = true)}>Cancel run</Button
				>
			{/if}
		{/snippet}

		{#if refreshError}
			<Notice tone="warn" class="mb-4">{refreshError} Showing the state last read.</Notice>
		{/if}
		<ComputeNetworkNotice computeNetwork={detail.compute_network} class="mb-4" />
		{#if run.state === 'UNKNOWN'}
			<Notice tone="warn" class="mb-4">
				Nest can’t tell whether Slurm accepted this run: its answer never arrived. It is never
				resubmitted, and its state stays unknown until an operator reconciles it.
			</Notice>
		{/if}

		<Properties label="Execution summary" class={WIDE_LABELS}>
			<Property label="Execution ID" mono>
				<span class="min-w-0 break-all">{run.execution_id}</span>
				<CopyButton text={run.execution_id} label="Copy execution ID" size="icon-xs" />
			</Property>
			<Property label="State">
				<StateMark state={toneOf(run.state)} label={stateLabel(run.state, run.cancel_requested)} />
				{#if run.stage}
					<span class="text-muted-foreground">· {STAGES[run.stage] ?? run.stage}</span>
				{/if}
				<span class="w-full text-small text-muted-foreground">
					{EVIDENCE[run.evidence] ?? run.evidence}
				</span>
			</Property>
			{#if run.error_kind}
				<Property label="Error">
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
				<Property label="Build log" stack>
					{@render output(
						latestBuild.log_tail,
						'Last lines of the environment build log',
						'max-h-80'
					)}
					<span class="text-small text-muted-foreground">
						The last lines of the failed environment build’s log, with the HPC system’s paths,
						accounts and known secrets hidden.
					</span>
				</Property>
			{/if}
			{#if run.exit_code !== null}
				<Property label="Exit code">
					{run.exit_code}{#if run.exit_signal}, signal {run.exit_signal}{/if}
					{#if run.outcome}
						<span class="text-muted-foreground">
							· the function {run.outcome === 'raised' ? 'raised an exception' : 'returned'}
						</span>
					{/if}
				</Property>
			{/if}
			<Property label="Submitter">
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
							ci.run_id ? `GitHub run ${ci.run_id}` : '',
							ci.sha ? `commit ${ci.sha.slice(0, 12)}` : ''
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
			<Property label="Kind" value={kindOf()} />
			{#if run.kind === 'execution'}
				{#if run.function}
					<Property label="Function" mono>
						<span class="min-w-0 break-all"
							>{run.function.qualname}<span class="text-muted-foreground"
								>{` · ${run.function.module}`}</span
							></span
						>
					</Property>
				{:else}
					<Property label="Function">{@render missing('Not recorded')}</Property>
				{/if}
				<Property label="Python">
					{#if run.python_version}{run.python_version}{:else}{@render missing('Not recorded')}{/if}
				</Property>
			{/if}
			{#if run.resources.job_name}
				<Property label="Job name" mono>
					<span class="min-w-0 break-all">{run.resources.job_name}</span>
				</Property>
			{/if}
			<Property label="Resources">
				{shape(run.resources)}
				{#if run.resources.time}
					<span class="text-muted-foreground">· walltime {run.resources.time}</span>
				{/if}
				{#if run.resources.memory}
					<span class="text-muted-foreground">· memory {run.resources.memory}</span>
				{/if}
			</Property>
			<Property label="Accepted" value={when(run.created_at)} />
			<Property label="Slurm job recorded" value={when(run.submitted_at)} />
			<Property label="Finished" value={when(run.finished_at)} />
			<Property label="Duration">
				{elapsed(run)}
				<span class="text-muted-foreground">(since accepted, including time queued)</span>
			</Property>
			<Property label="Slurm job">
				{#if run.slurm_job_id}<span class={CODE}>{run.slurm_job_id}</span>{:else}{@render missing(
						'None yet'
					)}{/if}
				{#if run.slurm_state}<span class="text-muted-foreground">· {run.slurm_state}</span>{/if}
			</Property>
		</Properties>

		<Section title="Timeline" id="timeline-h">
			{#each detail.attempts as a (a.attempt)}
				<div class="mb-4 last:mb-0">
					{#if detail.attempts.length > 1}
						<h3 class="mb-2 text-body font-medium">Attempt {a.attempt}</h3>
					{/if}
					<ol class="grid gap-1.5 text-body" aria-label="Attempt {a.attempt} timeline">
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
				<p class="text-body text-muted-foreground">No attempt recorded yet.</p>
			{/each}
		</Section>

		{#if detail.attempts.length && run.terminal && run.slurm_job_id !== null}
			{@const acct = detail.attempts[detail.attempts.length - 1].accounting}
			<Section title="Slurm accounting" id="accounting-h">
				{#if !acct}
					<p class="text-body text-muted-foreground">
						Not collected: this run ended before Nest stored Slurm accounting.
					</p>
				{:else if acct.status === 'pending'}
					<p class="text-body text-muted-foreground" aria-live="polite">
						Waiting for Slurm’s accounting record. It usually appears within a few minutes of the
						job ending; Nest keeps asking for up to a day.
					</p>
				{:else if acct.status === 'unavailable'}
					<Notice tone="warn">
						Slurm reported no final accounting record before Nest stopped asking. Nothing is assumed
						in its place.
					</Notice>
				{:else}
					<Properties label="Slurm accounting" class={WIDE_LABELS}>
						<Property label="Queue wait">
							{#if acct.queue_wait_seconds === null}{@render missing('Not reported')}{:else}{span(
									acct.queue_wait_seconds * 1000
								)}{/if}
						</Property>
						<Property label="Run time">
							{#if acct.elapsed_seconds === null}{@render missing('Not reported')}{:else}{span(
									acct.elapsed_seconds * 1000
								)}{/if}
						</Property>
						<Property label="Exit code">
							{#if acct.exit_code}<span class={CODE}>{acct.exit_code}</span>{:else}{@render missing(
									'Not reported'
								)}{/if}
							{#if acct.slurm_state}<span class="text-muted-foreground">· {acct.slurm_state}</span
								>{/if}
						</Property>
						<Property label="CPUs" value={cpuUse(acct)} />
						<Property label="GPUs" value={gpuUse(acct)} />
						<Property label="Memory" value={memoryUse(acct)} />
						<Property label="Nodes">
							{#if acct.node_list}<span class="min-w-0 font-mono text-small break-all"
									>{acct.node_list}</span
								>{:else}{@render missing('Not reported')}{/if}
						</Property>
					</Properties>
				{/if}
			</Section>
		{/if}

		{#if detail.attempts.length}
			{@const a = detail.attempts[detail.attempts.length - 1]}
			<Section title="Environment and runtime" id="identity-h">
				<Properties class={WIDE_LABELS}>
					<Property label="Environment" mono={!!a.environment_digest}>
						{#if a.environment_digest}<span class="min-w-0 break-all">{a.environment_digest}</span
							>{:else}{@render missing('None sent (the worker’s own environment)')}{/if}
					</Property>
					<Property label="Source" mono={!!a.source_digest}>
						{#if a.source_digest}<span class="min-w-0 break-all">{a.source_digest}</span
							>{:else}{@render missing('None sent')}{/if}
					</Property>
					<Property label="Runtime image" mono={!!a.runtime_digest}>
						{#if a.runtime_digest}<span class="min-w-0 break-all">{a.runtime_digest}</span
							>{:else}{@render missing('Not recorded')}{/if}
					</Property>
					<Property label="Worker protocol">
						{#if a.worker_protocol}{a.worker_protocol}{:else}{@render missing('Not recorded')}{/if}
					</Property>
					{#if a.nodes.length}
						<Property label="Nodes" mono>
							<span class="min-w-0 break-all">{a.nodes.join(', ')}</span>
						</Property>
					{/if}
				</Properties>
			</Section>
		{/if}

		<Section title="Output" id="output-h">
			{#if !detail.permissions.read_output && !readsWorker && !detail.permissions.build_log}
				<Notice>Output is visible to the submitter and Project admins.</Notice>
			{:else}
				{#if detail.permissions.read_output}
					<h3 class="mb-2 text-body font-medium">Result</h3>
					<div class="mb-6 text-body">
						{#if detail.output.result === 'available'}
							<p class="mb-2">
								{run.outcome === 'raised' || run.state === 'FAILED'
									? 'The function raised an exception; the SDK re-raises it, with its remote traceback.'
									: 'The function returned a value.'}
								<span class="text-muted-foreground">
									The Console never opens it: a result is a pickled Python object, and opening one
									can run code. Read it with the SDK:
								</span>
							</p>
							<CopyBlock
								label="Copy: Read the result"
								text={`import nest\nvalue = nest.Execution.attach("${run.execution_id}").result()`}
							/>
						{:else if detail.output.result === 'pending'}
							<p class="text-muted-foreground">No result yet: the run hasn’t finished.</p>
						{:else}
							<p class="text-muted-foreground">
								This run ended without a result{run.kind === 'batch'
									? ' (a batch job has none)'
									: ''}.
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
							<Tabs.List aria-label="Logs">
								<Tabs.Trigger value="output">Output</Tabs.Trigger>
								{#if readsWorker}
									<Tabs.Trigger value="worker">Worker log</Tabs.Trigger>
								{/if}
								{#if detail.permissions.build_log}
									<Tabs.Trigger value="build">Environment build log</Tabs.Trigger>
								{/if}
							</Tabs.List>
						</Tabs.Root>
					{:else}
						<h3 class="flex h-9 flex-1 items-center text-body font-medium">Output</h3>
					{/if}
					{#if logText}
						<label class="flex items-center gap-1.5 text-small text-muted-foreground">
							<input
								type="checkbox"
								checked={logHighlight.on}
								onchange={(e) => logHighlight.set(e.currentTarget.checked)}
							/>
							<span class="max-sm:sr-only">Highlight</span>
						</label>
						<CopyButton text={logText} label="Copy log" size="icon-xs" />
					{/if}
					{#if logTab !== 'build' && log?.status === 'available'}
						{@render download(
							`${path}/logs?stream=${shown}&download=1`,
							`execution-${run.execution_id}-${shown}.log`,
							shown === 'worker' ? 'Download worker log' : 'Download output'
						)}
					{:else if logTab === 'build' && buildLog?.status === 'available'}
						{@render download(
							`${path}/build-log?download=1`,
							`execution-${run.execution_id}-build.log`,
							'Download build log'
						)}
					{/if}
				</div>
				{#if logTab === 'build'}
					{@render envLog()}
				{:else if shown === 'output' && !detail.permissions.read_output}
					<Notice>Output is visible to the submitter and Project admins.</Notice>
				{:else if detail.output.log === 'batch'}
					<p class="text-body text-muted-foreground">
						A batch job writes its output wherever its own script says; Nest doesn’t keep it.
					</p>
				{:else if logError}
					<Notice tone="bad">{logError}</Notice>
				{:else if !log}
					<p class="text-body text-muted-foreground" aria-live="polite">
						{shown === 'worker' ? 'Reading the worker log…' : 'Reading the output…'}
					</p>
				{:else if log.status !== 'available'}
					<p class="text-body text-muted-foreground">{noLog(log, readsWorker)}</p>
				{:else}
					{#if shown === 'output' && log.rank !== null}
						<p class="mb-2 text-small text-muted-foreground">
							Rank {log.rank} of this distributed run. Read another rank with
							<code class="font-mono">nest execution logs --rank N</code>.
						</p>
					{/if}
					{#if log.truncated}
						<p class="mb-2 text-small text-muted-foreground">
							Showing the last {bytes(log.size - log.offset)} of {bytes(log.size)}, from the first
							whole line. The download has up to 1 MiB;
							<code class="font-mono"
								>nest execution logs{shown === 'worker' ? ' --worker' : ''}</code
							>
							reads all of it.
						</p>
					{/if}
					{#if log.text}
						{@render output(
							log.text,
							shown === 'worker' ? 'Worker log' : 'Function output',
							'max-h-128',
							shown === 'worker'
						)}
					{:else}
						<p class="text-body text-muted-foreground">
							{shown === 'worker' ? 'The worker log is empty.' : 'The function printed nothing.'}
						</p>
					{/if}
					<p class="mt-2 text-small text-muted-foreground">
						{shown === 'worker'
							? 'The worker job’s own lines and, for runs before separate output, the function’s. Shown to Platform administrators only, whatever their Project role.'
							: 'What the function wrote to stdout and stderr.'}
						Secrets this Nest knows of are shown as ***. Anything else is shown as printed.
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
		title="Cancel this run?"
		description="Nest asks Slurm to cancel job {run.slurm_job_id ??
			'(none yet)'}. Work it has done so far is lost, and it can’t be resumed."
		confirmLabel="Cancel run"
		cancelLabel="Keep running"
		danger
		onconfirm={() =>
			change(
				async () => {
					const outcome = await post<CancelOutcome>(`${path}/cancel`);
					fresh = null; // The page is read again with the run's new state.
					return outcome;
				},
				(r) => CANCELLED[r.outcome] ?? 'Cancellation requested.'
			)}
	/>
{/if}

{#snippet missing(text: string)}
	<span class="text-muted-foreground">{text}</span>
{/snippet}

<!-- Text, never markup: LogText renders text nodes and classes only. -->
{#snippet output(text: string, name: string, height = 'max-h-128', platform = false)}
	<LogText {text} {name} {height} {platform} />
{/snippet}

<!-- The listener's own file download, not a Console page. -->
{#snippet download(href: string, file: string, label: string)}
	<Button size="bar" variant="quiet" icon="download" {href} download={file}>
		<span class="max-sm:sr-only">{label}</span>
	</Button>
{/snippet}

{#snippet envLog()}
	<p class="mb-2 text-small text-muted-foreground">
		The latest attempt’s environment build job, for platform administrators. Members see only its
		state and failure reason. Every read is audited.
	</p>
	{#if !readsBuildLog}
		<p class="text-body text-muted-foreground">
			{latestBuild?.source === 'cache_hit'
				? 'The environment was ready already (cache hit), so no build job ran.'
				: 'No environment build recorded for the latest attempt.'}
		</p>
	{:else if buildLogError}
		<Notice tone="bad">{buildLogError}</Notice>
	{:else if !buildLog}
		<p class="text-body text-muted-foreground" aria-live="polite">Reading the build log…</p>
	{:else if buildLog.status !== 'available'}
		<p class="text-body text-muted-foreground">{noLog(buildLog)}</p>
	{:else}
		{#if buildLog.truncated}
			<p class="mb-2 text-small text-muted-foreground">
				Showing the last {bytes(buildLog.size - buildLog.offset)} of {bytes(buildLog.size)}, from
				the first whole line. The download has up to 1 MiB.
			</p>
		{/if}
		{#if buildLog.text}
			{@render output(buildLog.text, 'Environment build log')}
		{:else}
			<p class="text-body text-muted-foreground">The log is empty.</p>
		{/if}
		<p class="mt-2 text-small text-muted-foreground">
			Secrets this Nest knows of are shown as ***.
		</p>
	{/if}
{/snippet}
