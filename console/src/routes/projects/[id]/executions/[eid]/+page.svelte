<script lang="ts">
	import DownloadIcon from '@lucide/svelte/icons/download';
	import RefreshCwIcon from '@lucide/svelte/icons/refresh-cw';
	import { onDestroy, untrack } from 'svelte';
	import { invalidate, invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, get, post, q, SHELL, SignedOut, type Shell } from '#lib/api.ts';
	import { change } from '#lib/change.ts';
	import ConfirmDialog from '#lib/components/ConfirmDialog.svelte';
	import CopyBlock from '#lib/components/CopyBlock.svelte';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import * as Tabs from '#lib/components/ui/tabs/index.js';
	import {
		accessPeople,
		buildStep,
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
		type LogStream
	} from '#lib/executions.ts';
	import { describe, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const trail = $derived([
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
	// reached. `output` is what the function printed; `worker`, the whole worker job log,
	// is offered to Platform administrators only, and the listener checks that again.
	let stream = $state<LogStream>('output');
	let logs = $state<Record<LogStream, ExecutionLog | null>>({ output: null, worker: null });
	let logErrors = $state<Record<LogStream, string | null>>({ output: null, worker: null });
	let logLoading = $state<Record<LogStream, boolean>>({ output: false, worker: false });
	const readsLog = $derived(
		!!detail && detail.permissions.read_output && detail.output.log === 'available'
	);
	const readsWorker = $derived(readsLog && !!detail?.permissions.read_worker_log);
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
				// then shows it as private or gone.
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
			if (readsLog && !gone) {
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
		if (readsLog && logs[which] === null && !logLoading[which] && logErrors[which] === null)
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

	interface Step {
		at: string | null;
		text: string;
		tone: 'ok' | 'bad' | 'warn' | 'info' | 'plain';
	}

	/** An attempt's recorded evidence, in order: only what Nest wrote down, nothing inferred. */
	function steps(a: Attempt): Step[] {
		const out: Step[] = [{ at: a.created_at, text: 'Accepted by Nest', tone: 'plain' }];
		if (a.sbatch_started_at)
			out.push({ at: a.sbatch_started_at, text: 'Sent to Slurm (sbatch)', tone: 'plain' });
		if (a.submitted_at)
			out.push({
				at: a.submitted_at,
				text: a.slurm_job_id ? `Slurm accepted job ${a.slurm_job_id}` : 'Slurm accepted it',
				tone: 'info'
			});
		if (a.cancel_requested_at)
			out.push({ at: a.cancel_requested_at, text: 'Cancellation requested', tone: 'warn' });
		if (a.cancel_signalled_at)
			out.push({ at: a.cancel_signalled_at, text: 'scancel sent', tone: 'warn' });
		// The build step goes where its time puts it: a build's sbatch is the first one sent.
		if (a.environment_build) {
			const b = buildStep(
				a.environment_build,
				['SUCCEEDED', 'FAILED', 'CANCELLED', 'UNKNOWN'].includes(a.state)
			);
			const t = b.at ? Date.parse(b.at) : Infinity;
			const i = out.findIndex((s) => s.at !== null && Date.parse(s.at) > t);
			out.splice(i < 0 ? out.length : i, 0, b);
		}
		if (a.state === 'UNKNOWN')
			out.push({
				at: a.finished_at,
				text: 'Unknown: Slurm’s answer never arrived. Nest never resubmits it; an operator reconciles it.',
				tone: 'warn'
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

	const DOT = {
		ok: 'bg-state-finished',
		warn: 'bg-state-preempting',
		bad: 'bg-destructive',
		plain: 'bg-faint',
		info: 'bg-nest'
	};
</script>

{#if data.detail && !data.detail.ok && data.detail.why === 'refused'}
	<Page title="Execution" {trail}>
		<EmptyState variant="onboarding" title="This run is private">
			{#snippet lead()}
				Only the member who submitted it and the Project’s Owner and Admins can see it.
			{/snippet}
		</EmptyState>
	</Page>
{:else if data.detail && !data.detail.ok}
	<Unavailable why={data.detail.why} title="Execution" trail={trail.slice(0, 1)} />
{:else if data.unavailable || !detail || !run}
	<Page title="Execution" {trail}>
		<EmptyState variant="onboarding" title="Executions aren’t recorded here">
			{#snippet lead()}
				This Nest doesn’t keep an Execution Registry, so it has no execution history to show.
			{/snippet}
		</EmptyState>
	</Page>
{:else}
	<Page title="Execution {run.execution_id.slice(0, 12)}" {trail}>
		{#snippet actions()}
			<Button size="sm" variant="ghost" pending={refreshing} onclick={refresh} aria-label="Refresh">
				<RefreshCwIcon /> Refresh
			</Button>
			{#if detail.permissions.cancel}
				<Button
					size="sm"
					variant="outline"
					class="text-destructive"
					onclick={() => (cancelOpen = true)}>Cancel run</Button
				>
			{/if}
		{/snippet}

		{#if refreshError}
			<div class="mb-5">
				<Callout tone="warn">{refreshError} Showing the state last read.</Callout>
			</div>
		{/if}
		{#if run.state === 'UNKNOWN'}
			<div class="mb-5">
				<Callout tone="warn">
					Nest can’t tell whether Slurm accepted this run: its answer never arrived. It is never
					resubmitted, and its state stays unknown until an operator reconciles it.
				</Callout>
			</div>
		{/if}

		<dl
			class="mb-2 grid grid-cols-1 gap-x-4 gap-y-2 text-[13px] sm:grid-cols-[10rem_1fr]"
			aria-label="Execution summary"
		>
			<dt class="text-muted-foreground">Execution ID</dt>
			<dd class="flex min-w-0 items-center gap-1">
				<span class="font-mono text-[12.5px] break-all">{run.execution_id}</span>
				<CopyButton text={run.execution_id} label="Copy execution ID" />
			</dd>
			<dt class="text-muted-foreground">State</dt>
			<dd>
				<Status tone={toneOf(run.state)}>{stateLabel(run.state, run.cancel_requested)}</Status>
				{#if run.stage}<span class="text-muted-foreground"
						>{` · ${STAGES[run.stage] ?? run.stage}`}</span
					>{/if}
				<span class="block text-xs text-muted-foreground"
					>{EVIDENCE[run.evidence] ?? run.evidence}</span
				>
			</dd>
			{#if run.error_kind}
				<dt class="text-muted-foreground">Error</dt>
				<dd>
					<span class="font-mono text-[12.5px]">{run.error_kind}</span>
					{#if run.error_message}<span class="block break-words whitespace-pre-wrap"
							>{run.error_message}</span
						>{/if}
				</dd>
			{/if}
			{#if latestBuild?.state === 'failed' && latestBuild.log_tail}
				<dt class="text-muted-foreground">Build log</dt>
				<dd>
					<!-- Text, never markup: Svelte escapes it. Focusable, so the keyboard scrolls it (WCAG 2.1.1). -->
					<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
					<pre
						class="max-h-[20rem] overflow-auto rounded-md border border-divider bg-muted/50 p-3 font-mono text-[12px] leading-[1.5] break-words whitespace-pre-wrap"
						tabindex="0"
						aria-label="Last lines of the environment build log">{latestBuild.log_tail}</pre>
					<span class="block text-xs text-muted-foreground"
						>The last lines of the failed environment build’s log, with the HPC system’s paths,
						accounts and known secrets hidden.</span
					>
				</dd>
			{/if}
			{#if run.exit_code !== null}
				<dt class="text-muted-foreground">Exit code</dt>
				<dd>
					{run.exit_code}{#if run.exit_signal}, signal {run.exit_signal}{/if}
					{#if run.outcome}<span class="text-muted-foreground"
							>{` · the function ${run.outcome === 'raised' ? 'raised an exception' : 'returned'}`}</span
						>{/if}
				</dd>
			{/if}
			<dt class="text-muted-foreground">Submitter</dt>
			<dd class="min-w-0">
				{#if !run.mine && run.owner?.ci}
					{@const ci = run.owner.ci}
					{#if ci.request_id}
						<a
							class="underline-offset-4 hover:underline"
							href={resolve('/projects/[id]/ci-access/[rid]', { id: data.id, rid: ci.request_id })}
							>{submitter(run)}</a
						>
					{:else}
						{submitter(run)}
					{/if}
					<span class="block text-xs break-words text-muted-foreground"
						>{[
							refLabel(ci.ref),
							ci.run_id ? `GitHub run ${ci.run_id}` : '',
							ci.sha ? `commit ${ci.sha.slice(0, 12)}` : ''
						]
							.filter(Boolean)
							.join(' · ')}</span
					>
					{#if accessPeople(ci)}
						<span class="block text-xs text-muted-foreground">{accessPeople(ci)}</span>
					{/if}
				{:else}
					{submitter(run)}
				{/if}
			</dd>
			<dt class="text-muted-foreground">Kind</dt>
			<dd>{kindOf()}</dd>
			{#if run.kind === 'execution'}
				<dt class="text-muted-foreground">Function</dt>
				{#if run.function}
					<dd class="min-w-0 font-mono text-[12.5px] break-all">
						{run.function.qualname}<span class="text-muted-foreground"
							>{` · ${run.function.module}`}</span
						>
					</dd>
				{:else}
					<dd class="text-muted-foreground">Not recorded</dd>
				{/if}
				<dt class="text-muted-foreground">Python</dt>
				<dd class={run.python_version ? 'tabular-nums' : 'text-muted-foreground'}>
					{run.python_version ?? 'Not recorded'}
				</dd>
			{/if}
			{#if run.resources.job_name}
				<dt class="text-muted-foreground">Job name</dt>
				<dd class="font-mono text-[12.5px] break-all">{run.resources.job_name}</dd>
			{/if}
			<dt class="text-muted-foreground">Resources</dt>
			<dd>
				{shape(run.resources)}{#if run.resources.time}<span class="text-muted-foreground"
						>{` · walltime ${run.resources.time}`}</span
					>{/if}{#if run.resources.memory}<span class="text-muted-foreground"
						>{` · memory ${run.resources.memory}`}</span
					>{/if}
			</dd>
			<dt class="text-muted-foreground">Accepted</dt>
			<dd>{when(run.created_at)}</dd>
			<dt class="text-muted-foreground">Submitted to Slurm</dt>
			<dd>{when(run.submitted_at)}</dd>
			<dt class="text-muted-foreground">Finished</dt>
			<dd>{when(run.finished_at)}</dd>
			<dt class="text-muted-foreground">Duration</dt>
			<dd>
				{elapsed(run)}
				<span class="text-muted-foreground">(since accepted, including time queued)</span>
			</dd>
			<dt class="text-muted-foreground">Slurm job</dt>
			<dd class="font-mono text-[12.5px]">
				{run.slurm_job_id ?? '—'}{#if run.slurm_state}<span class="font-sans text-muted-foreground"
						>{` · ${run.slurm_state}`}</span
					>{/if}
			</dd>
		</dl>

		<Section
			title="Timeline"
			lead="What Nest recorded for each attempt, oldest first. Nothing is inferred."
			id="timeline-h"
		>
			{#each detail.attempts as a (a.attempt)}
				<div class="mb-4 last:mb-0">
					{#if detail.attempts.length > 1}
						<h3 class="mb-2 text-[13px] font-medium">Attempt {a.attempt}</h3>
					{/if}
					<ol class="grid gap-1.5 text-[13px]" aria-label="Attempt {a.attempt} timeline">
						{#each steps(a) as s, i (i)}
							<li
								class="grid grid-cols-[0.75rem_1fr] items-baseline gap-2 sm:grid-cols-[0.75rem_11rem_1fr]"
							>
								<span
									class={['size-1.5 translate-y-[-1px] rounded-full', DOT[s.tone]]}
									aria-hidden="true"
								></span>
								<span class="hidden text-muted-foreground tabular-nums sm:inline">{when(s.at)}</span
								>
								<span class="break-words"
									>{s.text}<span class="text-muted-foreground sm:hidden">
										{s.at ? ` · ${when(s.at)}` : ''}</span
									></span
								>
							</li>
						{/each}
					</ol>
					{#if a.error_kind && a.attempt !== run.attempt}
						<p class="mt-1 font-mono text-xs text-muted-foreground">{a.error_kind}</p>
					{/if}
				</div>
			{:else}
				<p class="text-[13px] text-muted-foreground">No attempt recorded yet.</p>
			{/each}
		</Section>

		{#if detail.attempts.length && run.terminal && run.slurm_job_id !== null}
			{@const acct = detail.attempts[detail.attempts.length - 1].accounting}
			<Section
				title="Slurm accounting"
				lead="What Slurm’s accounting reported for the latest attempt after its job ended. A value Slurm didn’t report is shown as not reported, never as zero."
				id="accounting-h"
			>
				{#if !acct}
					<p class="text-[13px] text-muted-foreground">
						Not collected: this run ended before Nest stored Slurm accounting.
					</p>
				{:else if acct.status === 'pending'}
					<p class="text-[13px] text-muted-foreground" aria-live="polite">
						Waiting for Slurm’s accounting record. It usually appears within a few minutes of the
						job ending; Nest keeps asking for up to a day.
					</p>
				{:else if acct.status === 'unavailable'}
					<Callout tone="warn">
						Slurm reported no final accounting record before Nest stopped asking. Nothing is assumed
						in its place.
					</Callout>
				{:else}
					<dl
						class="grid grid-cols-1 gap-x-4 gap-y-2 text-[13px] sm:grid-cols-[10rem_1fr]"
						aria-label="Slurm accounting"
					>
						<dt class="text-muted-foreground">Queue wait</dt>
						<dd class="tabular-nums">
							{acct.queue_wait_seconds === null
								? 'Not reported'
								: span(acct.queue_wait_seconds * 1000)}
						</dd>
						<dt class="text-muted-foreground">Run time</dt>
						<dd class="tabular-nums">
							{acct.elapsed_seconds === null ? 'Not reported' : span(acct.elapsed_seconds * 1000)}
						</dd>
						<dt class="text-muted-foreground">Exit code</dt>
						<dd>
							<span class="font-mono text-[12.5px]">{acct.exit_code ?? 'Not reported'}</span>
							{#if acct.slurm_state}<span class="text-muted-foreground"
									>{` · ${acct.slurm_state}`}</span
								>{/if}
						</dd>
						<dt class="text-muted-foreground">CPUs</dt>
						<dd>{cpuUse(acct)}</dd>
						<dt class="text-muted-foreground">GPUs</dt>
						<dd>{gpuUse(acct)}</dd>
						<dt class="text-muted-foreground">Memory</dt>
						<dd>{memoryUse(acct)}</dd>
						<dt class="text-muted-foreground">Nodes</dt>
						<dd
							class={acct.node_list ? 'font-mono text-[12.5px] break-all' : 'text-muted-foreground'}
						>
							{acct.node_list ?? 'Not reported'}
						</dd>
					</dl>
				{/if}
			</Section>
		{/if}

		{#if detail.attempts.length}
			{@const a = detail.attempts[detail.attempts.length - 1]}
			<Section
				title="Environment and runtime"
				lead="The identity the latest attempt recorded. Runs from before Nest recorded a value show it as not recorded."
				id="identity-h"
			>
				<dl class="grid grid-cols-1 gap-x-4 gap-y-2 text-[13px] sm:grid-cols-[10rem_1fr]">
					<dt class="text-muted-foreground">Environment</dt>
					<dd class="font-mono text-[12.5px] break-all">
						{a.environment_digest ?? 'None sent (the worker’s own environment)'}
					</dd>
					<dt class="text-muted-foreground">Source</dt>
					<dd class="font-mono text-[12.5px] break-all">{a.source_digest ?? 'None sent'}</dd>
					<dt class="text-muted-foreground">Runtime image</dt>
					{#if a.runtime_digest}
						<dd class="font-mono text-[12.5px] break-all">{a.runtime_digest}</dd>
					{:else}
						<dd class="text-muted-foreground">Not recorded</dd>
					{/if}
					<dt class="text-muted-foreground">Worker protocol</dt>
					<dd>{a.worker_protocol ?? 'Not recorded'}</dd>
					{#if a.nodes.length}
						<dt class="text-muted-foreground">Nodes</dt>
						<dd class="font-mono text-[12.5px] break-all">{a.nodes.join(', ')}</dd>
					{/if}
				</dl>
			</Section>
		{/if}

		<Section title="Output" id="output-h">
			{#if !detail.permissions.read_output}
				<Callout>
					A run’s output is private to the member who submitted it and the Project’s Owner and
					Admins.
				</Callout>
			{:else}
				<h3 class="mb-2 text-[13px] font-medium">Result</h3>
				<div class="mb-6 text-[13px]">
					{#if detail.output.result === 'available'}
						<p class="mb-2">
							{run.outcome === 'raised' || run.state === 'FAILED'
								? 'The function raised an exception; the SDK re-raises it, with its remote traceback.'
								: 'The function returned a value.'}
							The Console never opens it: a result is a pickled Python object, and opening one can run
							code. Read it with the SDK:
						</p>
						<CopyBlock
							label="Read the result"
							lines={[
								'import nest',
								`value = nest.Execution.attach("${run.execution_id}").result()`
							]}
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

				<div class="mb-2 flex items-center gap-2">
					{#if readsWorker || detail.permissions.build_log}
						<Tabs.Root bind:value={() => logTab, pickLog} class="flex-1">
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
						<h3 class="flex-1 text-[13px] font-medium">Output</h3>
					{/if}
					{#if logTab !== 'build' && log?.status === 'available'}
						<!-- The listener's own file download, not a Console page: resolve() doesn't apply. -->
						<!-- eslint-disable svelte/no-navigation-without-resolve -->
						<a
							href="{path}/logs?stream={shown}&download=1"
							class="inline-flex items-center gap-1 text-[13px] text-link underline-offset-3 hover:underline [&_svg]:size-3.5"
							download="execution-{run.execution_id}-{shown}.log"
						>
							<DownloadIcon aria-hidden="true" />
							{shown === 'worker' ? 'Download worker log' : 'Download output'}
						</a>
						<!-- eslint-enable svelte/no-navigation-without-resolve -->
					{/if}
				</div>
				{#if logTab === 'build'}
					{@render envLog()}
				{:else if detail.output.log === 'batch'}
					<p class="text-[13px] text-muted-foreground">
						A batch job writes its output wherever its own script says; Nest doesn’t keep it.
					</p>
				{:else if logError}
					<Callout tone="bad">{logError}</Callout>
				{:else if !log}
					<p class="text-[13px] text-muted-foreground" aria-live="polite">
						{shown === 'worker' ? 'Reading the worker log…' : 'Reading the output…'}
					</p>
				{:else if log.status !== 'available'}
					<p class="text-[13px] text-muted-foreground">{noLog(log, readsWorker)}</p>
				{:else}
					{#if shown === 'output' && log.rank !== null}
						<p class="mb-2 text-xs text-muted-foreground">
							Rank {log.rank} of this distributed run. Read another rank with
							<code class="font-mono">nest execution logs --rank N</code>.
						</p>
					{/if}
					{#if log.truncated}
						<p class="mb-2 text-xs text-muted-foreground">
							Showing the last {bytes(log.size - log.offset)} of {bytes(log.size)}, from the first
							whole line. The download has up to 1 MiB;
							<code class="font-mono"
								>nest execution logs{shown === 'worker' ? ' --worker' : ''}</code
							>
							reads all of it.
						</p>
					{/if}
					{#if log.text}
						<!-- Text, never markup: Svelte escapes it. Focusable, so the keyboard scrolls it (WCAG 2.1.1). -->
						<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
						<pre
							class="max-h-[32rem] overflow-auto rounded-md border border-divider bg-muted/50 p-3 font-mono text-[12px] leading-[1.5] break-words whitespace-pre-wrap"
							tabindex="0"
							aria-label={shown === 'worker' ? 'Worker log' : 'Function output'}>{log.text}</pre>
					{:else}
						<p class="text-[13px] text-muted-foreground">
							{shown === 'worker' ? 'The worker log is empty.' : 'The function printed nothing.'}
						</p>
					{/if}
					<p class="mt-2 text-xs text-muted-foreground">
						{shown === 'worker'
							? 'The worker job’s own lines and, for runs before separate output, the function’s. Shown to Platform administrators only.'
							: 'What the function wrote to stdout and stderr.'}
						Secrets this Nest knows of are shown as ***. Anything else is shown as printed.
					</p>
				{/if}
			{/if}
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={cancelOpen}
		title="Cancel this run?"
		description="Nest asks Slurm to cancel job {run.slurm_job_id ??
			'(none yet)'}. Work it has done so far is lost, and it can’t be resumed."
		confirm="Cancel run"
		run={() =>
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

{#snippet logText(view: ExecutionLog, name: string)}
	{#if view.truncated}
		<p class="mb-2 text-xs text-muted-foreground">
			Showing the last {bytes(view.size - view.offset)} of {bytes(view.size)}, from the first whole
			line. The download has up to 1 MiB.
		</p>
	{/if}
	{#if view.text}
		<!-- Text, never markup: Svelte escapes it. Focusable, so the keyboard scrolls it (WCAG 2.1.1). -->
		<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
		<pre
			class="max-h-[32rem] overflow-auto rounded-md border border-divider bg-muted/50 p-3 font-mono text-[12px] leading-[1.5] break-words whitespace-pre-wrap"
			tabindex="0"
			aria-label={name}>{view.text}</pre>
	{:else}
		<p class="text-[13px] text-muted-foreground">The log is empty.</p>
	{/if}
{/snippet}

{#snippet envLog()}
	{#if run}
		<div class="mb-2 flex items-center gap-2">
			<p class="flex-1 text-xs text-muted-foreground">
				The latest attempt’s environment build job, for platform administrators. Members see only
				its state and failure reason. Every read is audited.
			</p>
			{#if buildLog?.status === 'available'}
				<!-- eslint-disable svelte/no-navigation-without-resolve -->
				<a
					href="{path}/build-log?download=1"
					class="inline-flex items-center gap-1 text-[13px] text-link underline-offset-3 hover:underline [&_svg]:size-3.5"
					download="execution-{run.execution_id}-build.log"
				>
					<DownloadIcon aria-hidden="true" /> Download build log
				</a>
				<!-- eslint-enable svelte/no-navigation-without-resolve -->
			{/if}
		</div>
		{#if !readsBuildLog}
			<p class="text-[13px] text-muted-foreground">
				{latestBuild?.source === 'cache_hit'
					? 'The environment was ready already (cache hit), so no build job ran.'
					: 'No environment build recorded for the latest attempt.'}
			</p>
		{:else if buildLogError}
			<Callout tone="bad">{buildLogError}</Callout>
		{:else if !buildLog}
			<p class="text-[13px] text-muted-foreground" aria-live="polite">Reading the build log…</p>
		{:else if buildLog.status !== 'available'}
			<p class="text-[13px] text-muted-foreground">{noLog(buildLog)}</p>
		{:else}
			{@render logText(buildLog, 'Environment build log')}
			<p class="mt-2 text-xs text-muted-foreground">Secrets this Nest knows of are shown as ***.</p>
		{/if}
	{/if}
{/snippet}
