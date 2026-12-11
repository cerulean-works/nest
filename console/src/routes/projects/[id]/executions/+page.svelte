<script lang="ts">
	import { resolve } from '$app/paths';
	import { get, q, type Shell } from '#lib/api.ts';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import DataTable, { ROW_LINK, type Column } from '#lib/components/DataTable.svelte';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import NativeSelect from '#lib/components/project/NativeSelect.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import {
		elapsed,
		listQuery,
		PAGE_SIZE,
		RANGES,
		shape,
		shapeCore,
		since,
		STATES,
		stateLabel,
		submitter,
		toneOf,
		type ExecutionList,
		type ExecutionRow
	} from '#lib/executions.ts';
	import { describe, short, title, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const trail = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const path = $derived(`/api/projects/${q(data.id)}/executions`);

	// The first page comes with the page; filters and further pages are read in place.
	const first = $derived(data.first?.ok ? data.first.value : null);
	let stateFilter = $state('');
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
	const filtered = $derived(stateFilter !== '' || range !== '0' || mine);

	async function read(page: string | null) {
		loading = true;
		failure = null;
		try {
			const answer = await get<ExecutionList>(
				path + listQuery({ limit: PAGE_SIZE, state: stateFilter, mine, since: since(range), page })
			);
			rows = page ? [...shown, ...answer.executions] : answer.executions;
			next = answer.next_page_token;
			platform = answer.platform;
			reason = answer.reason;
		} catch (error) {
			failure = describe(error);
		} finally {
			loading = false;
		}
	}

	const STATE_OPTIONS = [
		{ value: '', label: 'All states' },
		...STATES.map((s) => ({ value: s, label: stateLabel(s) }))
	];

	const COLUMNS: Column[] = [
		{ id: 'id', label: 'Execution', fill: true, clip: true },
		{ id: 'state', label: 'State' },
		{ id: 'created', label: 'Accepted', from: 'sm' },
		{ id: 'elapsed', label: 'Duration', align: 'end', from: 'md' },
		{ id: 'owner', label: 'Submitter', from: 'lg' },
		{ id: 'shape', label: 'Resources', from: 'lg' },
		{ id: 'job', label: 'Slurm job', align: 'end', from: 'lg' }
	];
</script>

{#if notGranted}
	<Page title="Executions" {trail}>
		<EmptyState variant="onboarding" title="Not set up to run here">
			{#snippet lead()}
				This Project isn’t granted {served ? `the ${served} Platform` : 'the Platform'}
				this Nest runs on, so it has no runs here. The operator grants a Project its Platforms.
			{/snippet}
		</EmptyState>
	</Page>
{:else if data.first && !data.first.ok}
	<Unavailable why={data.first.why} title="Executions" {trail} />
{:else if data.unavailable}
	<Page title="Executions" {trail}>
		<EmptyState variant="onboarding" title="Executions aren’t recorded here">
			{#snippet lead()}
				This Nest doesn’t keep an Execution Registry, so it has no execution history to show. The
				operator turns it on.
			{/snippet}
		</EmptyState>
	</Page>
{:else}
	<Page title="Executions" {trail}>
		<p class="mb-4 text-[13px] text-muted-foreground">
			Every run in this Project{#if served}&nbsp;on <span class="font-medium">{served}</span>{/if},
			newest first. The list shows Nest’s records; open a run to ask Slurm for its current state. A
			run’s output is visible to its submitter and the Project’s admins.
		</p>

		<form
			class="mb-4 flex flex-wrap items-end gap-3"
			aria-label="Filter Executions"
			onsubmit={(e) => {
				e.preventDefault();
				read(null);
			}}
		>
			<label class="grid gap-1 text-xs text-muted-foreground">
				State
				<NativeSelect
					bind:value={stateFilter}
					options={STATE_OPTIONS}
					class="w-40"
					onchange={() => read(null)}
				/>
			</label>
			<label class="grid gap-1 text-xs text-muted-foreground">
				Accepted
				<NativeSelect
					bind:value={range}
					options={RANGES}
					class="w-40"
					onchange={() => read(null)}
				/>
			</label>
			<label class="flex h-8 items-center gap-2 text-[13px]">
				<input
					type="checkbox"
					class="size-4 accent-nest"
					bind:checked={mine}
					onchange={() => read(null)}
				/>
				Only mine
			</label>
		</form>

		{#if failure}
			<div class="mb-4"><Callout tone="bad">{failure}</Callout></div>
		{/if}

		{#if shown.length === 0 && !filtered && !loading && !failure}
			<EmptyState variant="onboarding" title="No Executions yet">
				{#snippet lead()}
					Runs appear here once someone in this Project calls <code class="font-mono"
						>.remote()</code
					>
					or <code class="font-mono">.submit()</code> on a
					<code class="font-mono">@nest.remote</code> function.
				{/snippet}
			</EmptyState>
		{:else}
			<div aria-busy={loading}>
				<DataTable
					label="Executions"
					columns={COLUMNS}
					rows={shown}
					key={(r: ExecutionRow) => r.execution_id}
				>
					{#snippet cell(r: ExecutionRow, col: string)}
						{#if col === 'id'}
							{@const name = r.function?.qualname || r.resources.job_name || ''}
							{@const href = resolve('/projects/[id]/executions/[eid]', {
								id: data.id,
								eid: r.execution_id
							})}
							<!-- The function is the label; the short id and its copy button sit under it. -->
							{#if name}
								<a class={[ROW_LINK, 'block truncate font-medium']} {href} title={name}>
									{r.kind === 'batch' ? 'Batch job · ' : ''}{name}
								</a>
								<div class="flex min-w-0 items-center gap-1 text-xs text-muted-foreground">
									<span class="truncate font-mono" title={r.execution_id}
										>{r.execution_id.slice(0, 12)}</span
									>
									<CopyButton
										text={r.execution_id}
										label="Copy execution ID {r.execution_id}"
										class="relative z-10"
									/>
								</div>
							{:else}
								<div class="flex min-w-0 items-center gap-1">
									<a
										class={[ROW_LINK, 'truncate font-mono text-[12.5px]']}
										{href}
										title={r.execution_id}
										>{r.kind === 'batch' ? 'Batch job · ' : ''}{r.execution_id.slice(0, 12)}</a
									>
									<CopyButton
										text={r.execution_id}
										label="Copy execution ID {r.execution_id}"
										class="relative z-10"
									/>
								</div>
							{/if}
						{:else if col === 'state'}
							<span title={r.error_kind ?? undefined}>
								<Status tone={toneOf(r.state)}>{stateLabel(r.state, r.cancel_requested)}</Status>
								{#if r.error_kind}<span class="sr-only">({r.error_kind})</span>{/if}
							</span>
						{:else if col === 'owner'}
							{@const who = submitter(r)}
							{#if !r.mine && r.owner?.ci?.request_id}
								<a
									class="relative z-10 block max-w-[10rem] truncate underline-offset-4 hover:underline"
									title={who}
									href={resolve('/projects/[id]/ci-access/[rid]', {
										id: data.id,
										rid: r.owner.ci.request_id
									})}>{who}</a
								>
							{:else}
								<span class="block max-w-[10rem] truncate" title={who}>{who}</span>
							{/if}
						{:else if col === 'created'}
							<time datetime={r.created_at ?? undefined} title={when(r.created_at)}
								>{short(r.created_at)}</time
							>
						{:else if col === 'elapsed'}
							{elapsed(r)}
						{:else if col === 'shape'}
							{@const core = shapeCore(r.resources)}
							{@const part = r.resources.partition}
							<span class="flex items-baseline gap-1 whitespace-nowrap" title={shape(r.resources)}>
								{#if core}<span class="max-w-[12rem] truncate">{core}</span>{/if}
								{#if core && part}<span aria-hidden="true">·</span>{/if}
								{#if part}<span class="max-w-[8rem] truncate">{part}</span>{/if}
								{#if !core && !part}—{/if}
							</span>
						{:else}
							<span class="font-mono text-[12.5px]">{r.slurm_job_id ?? '—'}</span>
						{/if}
					{/snippet}
					{#snippet empty()}No Executions match these filters.{/snippet}
					{#snippet footer()}
						{#if more}
							<Button
								variant="outline"
								size="sm"
								pending={loading}
								onclick={() => read(more ?? null)}>Show more</Button
							>
						{/if}
						<span class="text-xs text-muted-foreground"
							>{shown.length} shown{#if filtered}, filtered by {[
									stateFilter && title(stateFilter.toLowerCase()),
									range !== '0' && RANGES.find((x) => x.value === range)?.label.toLowerCase(),
									mine && 'your runs'
								]
									.filter(Boolean)
									.join(', ')}{/if}</span
						>
					{/snippet}
				</DataTable>
			</div>
		{/if}
	</Page>
{/if}
