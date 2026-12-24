<script lang="ts">
	import {
		Button,
		Checkbox,
		CopyBlock,
		EmptyState,
		FormError,
		Input,
		Label,
		Section,
		Select,
		StateMark
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, type Shell } from '#lib/api.ts';
	import {
		capabilityLabel,
		eventLabel,
		ghCommand,
		missingText,
		needsPlatform,
		NUMERIC_ID,
		REF,
		REPOSITORY,
		statusOf,
		eventRefWarning,
		WORKFLOW,
		type CILookup,
		type CIPrincipal,
		type CIRequest
	} from '#lib/ci.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import { day } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const view = $derived(data.ci.ok ? data.ci.value : null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const path = $derived(`/api/projects/${q(data.id)}/ci-access`);

	// ---- The request form ------------------------------------------------------------------

	let repository = $state('');
	let repositoryId = $state('');
	let ownerId = $state('');
	let ref = $state('refs/heads/main');
	let workflow = $state('.github/workflows/nest.yml');
	let events = $state<string[]>(['push']);
	let capabilities = $state<string[]>(['run.submit', 'run.read']);
	let platform = $state('');
	let note = $state('');
	let sending = $state(false);
	let formError = $state<string | null>(null);
	/** GitHub's answer, or the command to run when the server couldn't ask. */
	let looked = $state<{ repository: string; found: boolean; command: string } | null>(null);
	let looking = $state(false);
	/** Shown once the server says it needs the IDs pasted. */
	let askIds = $state(false);

	/** GitHub's own form of a repository name, the same in every language. */
	const REPO_FORMAT = 'owner/name';
	const repoValid = $derived(REPOSITORY.test(repository.trim()));
	const command = $derived(ghCommand(view?.gh_command ?? '', repository.trim()));
	const platformNeeded = $derived(needsPlatform(capabilities));
	/** The menu's word for no Platform: a select can't hold an empty value. */
	const NONE = 'none';
	const platformOptions = $derived([
		...(platformNeeded ? [] : [{ value: NONE, label: m.ci_platform_none() }]),
		...(view?.platforms ?? []).map((p) => ({ value: p.id, label: p.display_name }))
	]);
	$effect(() => {
		// The only granted Platform is the obvious choice.
		if (view && view.platforms.length === 1 && !platform) platform = view.platforms[0].id;
	});

	/** `list` with `value` in or out, in the order the form offers them. */
	const toggled = (all: readonly string[], list: string[], value: string, on: boolean) =>
		all.filter((x) => (x === value ? on : list.includes(x)));

	/** What's wrong before sending: a hint only, as the server checks every value again. */
	const problem = $derived.by(() => {
		if (!repoValid) return m.ci_problem_format({ field: 'repository', format: REPO_FORMAT });
		if (repositoryId && !NUMERIC_ID.test(repositoryId.trim()))
			return m.ci_problem_numeric_id({ field: 'repository_id' });
		if (ownerId && !NUMERIC_ID.test(ownerId.trim()))
			return m.ci_problem_numeric_id({ field: 'repository_owner_id' });
		if (!REF.test(ref.trim()))
			return m.ci_problem_ref({
				field: 'refs',
				branch: 'refs/heads/<branch>',
				tag: 'refs/tags/<tag>'
			});
		if (!WORKFLOW.test(workflow.trim()))
			return m.ci_problem_format({ field: 'workflows', format: '.github/workflows/<file>.yml' });
		if (!events.length) return m.ci_problem_events({ field: 'event_names' });
		if (!capabilities.length) return m.ci_problem_capability();
		if (platformNeeded && !platform) return m.ci_problem_platform();
		return null;
	});

	async function lookup() {
		const name = repository.trim();
		looking = true;
		formError = null;
		try {
			const r = await change(() => post<CILookup>(`${path}/lookup`, { repository: name }));
			looked = { repository: name, found: r.available, command: r.command };
			if (r.available && r.repository_id && r.repository_owner_id) {
				repositoryId = r.repository_id;
				ownerId = r.repository_owner_id;
				if (r.repository) repository = r.repository;
			} else askIds = true;
		} catch (failure) {
			formError = (failure as Error).message;
		} finally {
			looking = false;
		}
	}

	/** The server's own sentence for a refused request, which says exactly which rule. */
	function refusal(failure: unknown): string {
		const cause = (failure as Error).cause;
		if (cause instanceof ApiError) {
			if (cause.code === 'github_ids_required') {
				askIds = true;
				return m.ci_refusal_ids();
			}
			if (cause.code === 'ci_access_disabled') return m.ci_refusal_disabled();
			const message = cause.body?.message;
			if (typeof message === 'string') return message;
		}
		return (failure as Error).message;
	}

	async function submit(ev: SubmitEvent) {
		ev.preventDefault();
		if (problem) {
			formError = problem;
			return;
		}
		sending = true;
		formError = null;
		try {
			await change(
				() =>
					post<CIRequest>(`${path}/requests`, {
						repository: repository.trim(),
						repository_id: repositoryId.trim(),
						repository_owner_id: ownerId.trim(),
						ref: ref.trim(),
						workflow: workflow.trim(),
						events,
						capabilities,
						platform: platform || null,
						note: note.trim() || null
					}),
				m.ci_requested()
			);
			note = '';
		} catch (failure) {
			formError = refusal(failure);
		} finally {
			sending = false;
		}
	}

	// ---- The list --------------------------------------------------------------------------

	const COLUMNS: Column<CIRequest>[] = [
		{ id: 'repository', label: m.ci_repository(), minWidth: 150, cell: requestCell },
		{ id: 'status', label: m.common_status(), width: 160, cell: statusCell },
		{
			id: 'created',
			label: m.ci_col_requested(),
			align: 'end',
			from: 'sm',
			format: (r) => day(r.created_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: requestActions }
	];

	let acting = $state<CIRequest | null>(null);
	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	// ---- Session limits --------------------------------------------------------------------

	const PRINCIPALS: Column<CIPrincipal>[] = [
		{ id: 'principal', label: m.ci_principal(), minWidth: 160, cell: principalCell },
		{
			id: 'sessions',
			label: m.ci_sessions_at_once(),
			align: 'end',
			format: (p) => String(p.max_active_sessions)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: principalActions }
	];

	let limiting = $state<CIPrincipal | null>(null);
	let limitOpen = $state(false);
	let limit = $state('');
	/** A raise stops at the operator's maximum; a limit set above it can stay or come down. */
	const limitTop = $derived(
		Math.max(view?.session_limit_max ?? 1, limiting?.max_active_sessions ?? 1)
	);
	const limitValid = $derived(
		/^\d+$/.test(limit.trim()) && Number(limit) >= 1 && Number(limit) <= limitTop
	);

	async function saveLimit(reason: string) {
		const target = `${path}/principals/${q(limiting!.id)}/limits`;
		await change(
			() => post(target, { max_active_sessions: Number(limit), reason }),
			m.ci_limit_changed()
		);
	}
</script>

{#snippet requestCell(r: CIRequest)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{r.repository}</span>
		<span class="text-muted-foreground">{r.ref} · {r.workflow} · {r.capabilities.join(', ')}</span>
	</span>
{/snippet}

{#snippet statusCell(r: CIRequest)}
	{@const s = statusOf(r)}
	<StateMark state={s.tone} label={s.text} />
{/snippet}

{#snippet requestActions(r: CIRequest)}
	{#if r.status === 'pending'}
		<Button
			size="xs"
			variant="ghost"
			aria-label={m.ci_withdraw_aria({ repository: r.repository })}
			onclick={() => {
				acting = r;
				withdrawOpen = true;
			}}>{m.ci_withdraw()}</Button
		>
	{:else if r.status === 'approved'}
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label={m.ci_revoke_aria({ repository: r.repository })}
			onclick={() => {
				acting = r;
				revokeOpen = true;
			}}>{m.common_revoke()}</Button
		>
	{/if}
{/snippet}

{#snippet principalCell(p: CIPrincipal)}
	<span class="min-w-0 truncate" data-cell-hint>
		{p.repository ?? p.name}
		<span class="text-muted-foreground">
			{p.shared
				? m.ci_principal_shared()
				: p.repository
					? p.name
					: (p.description ?? m.ci_principal_by_operator())}
		</span>
	</span>
{/snippet}

{#snippet principalActions(p: CIPrincipal)}
	{#if !p.shared}
		<Button
			size="xs"
			variant="ghost"
			aria-label={m.ci_limit_aria({ name: p.repository ?? p.name })}
			onclick={() => {
				limiting = p;
				limit = String(p.max_active_sessions);
				limitOpen = true;
			}}>{m.ci_change()}</Button
		>
	{/if}
{/snippet}

{#if !data.ci.ok || !view}
	<Unavailable why={data.ci.ok ? 'missing' : data.ci.why} title={m.nav_ci_access()} {breadcrumbs} />
{:else}
	<Page title={m.nav_ci_access()} {breadcrumbs} width="narrow">
		<p class="text-body text-muted-foreground">{m.ci_intro()}</p>

		{#if !view.enabled}
			<Notice tone="warn" class="mt-4">
				{(view.missing.length > 1 ? m.ci_disabled_other : m.ci_disabled_one)({
					missing: missingText(view.missing)
				})}
			</Notice>
		{:else}
			<Section title={m.ci_request_title()} id="ci-new-h">
				<p class="mb-4 text-body text-muted-foreground">
					{m.ci_request_intro({ days: String(view.request_ttl_days) })}
				</p>
				<form class="grid gap-4" onsubmit={submit} novalidate>
					<div class="grid gap-1.5">
						<Label for="ci-repo">{m.ci_repository()}</Label>
						<div class="flex gap-2">
							<Input
								id="ci-repo"
								required
								autocomplete="off"
								spellcheck="false"
								placeholder={REPO_FORMAT}
								bind:value={repository}
								oninput={() => {
									looked = null;
									repositoryId = '';
									ownerId = '';
								}}
							/>
							{#if view.lookup_available}
								<Button pending={looking} disabled={!repoValid} onclick={lookup}
									>{m.ci_lookup()}</Button
								>
							{/if}
						</div>
						<p class="text-small text-muted-foreground">
							{#if looked?.found}
								{m.ci_lookup_found({ repository: looked.repository })}
							{:else}
								{m.ci_lookup_hint()}
							{/if}
						</p>
					</div>

					{#if askIds || !view.lookup_available || (looked && !looked.found)}
						<div class="grid gap-2">
							<p class="text-body">{m.ci_run_command()}</p>
							<CopyBlock label={m.ci_copy_command()} text={command} />
						</div>
					{/if}
					<div class="grid gap-3 sm:grid-cols-2">
						<div class="grid gap-1.5">
							<Label for="ci-repo-id">{m.ci_repository_id()}</Label>
							<Input
								id="ci-repo-id"
								inputmode="numeric"
								autocomplete="off"
								placeholder={view.lookup_available
									? m.ci_from_github()
									: m.ci_example({ example: '123456789' })}
								bind:value={repositoryId}
							/>
						</div>
						<div class="grid gap-1.5">
							<Label for="ci-owner-id">{m.ci_owner_id()}</Label>
							<Input
								id="ci-owner-id"
								inputmode="numeric"
								autocomplete="off"
								placeholder={view.lookup_available
									? m.ci_from_github()
									: m.ci_example({ example: '987654321' })}
								bind:value={ownerId}
							/>
						</div>
					</div>

					<div class="grid gap-3 sm:grid-cols-2">
						<div class="grid gap-1.5">
							<Label for="ci-ref">{m.ci_ref()}</Label>
							<Input id="ci-ref" required autocomplete="off" spellcheck="false" bind:value={ref} />
							<p class="text-small text-muted-foreground">
								{m.ci_ref_hint({ branch: 'refs/heads/<branch>', tag: 'refs/tags/<tag>' })}
							</p>
						</div>
						<div class="grid gap-1.5">
							<Label for="ci-workflow">{m.ci_workflow_file()}</Label>
							<Input
								id="ci-workflow"
								required
								autocomplete="off"
								spellcheck="false"
								bind:value={workflow}
							/>
							<p class="text-small text-muted-foreground">{m.ci_workflow_hint()}</p>
						</div>
					</div>

					<fieldset class="grid justify-items-start gap-2">
						<legend class="mb-2 text-body font-medium">{m.ci_runs_when()}</legend>
						{#each view.events as e (e)}
							<Label class="font-normal">
								<Checkbox
									bind:checked={
										() => events.includes(e), (on) => (events = toggled(view.events, events, e, on))
									}
								/>
								{eventLabel(e)}
							</Label>
						{/each}
						<p class="text-small text-muted-foreground">
							{m.ci_no_pull_requests()}
						</p>
						{#if eventRefWarning(events, ref.trim())}
							<p class="text-small text-state-preempting">
								{eventRefWarning(events, ref.trim())}
							</p>
						{/if}
					</fieldset>

					<fieldset class="grid justify-items-start gap-2">
						<legend class="mb-2 text-body font-medium">{m.ci_workflow_can()}</legend>
						{#each view.capabilities as c (c)}
							<Label class="font-normal">
								<Checkbox
									bind:checked={
										() => capabilities.includes(c),
										(on) => (capabilities = toggled(view.capabilities, capabilities, c, on))
									}
								/>
								<span>
									{capabilityLabel(c)} <span class="text-muted-foreground">({c})</span>
								</span>
							</Label>
						{/each}
					</fieldset>

					<div class="grid gap-1.5">
						<Label for="ci-platform">{m.nav_platform()}</Label>
						<Select.Root
							type="single"
							bind:value={
								() => platform || (platformNeeded ? '' : NONE),
								(v) => (platform = v === NONE ? '' : v)
							}
							items={platformOptions}
						>
							<Select.Trigger
								id="ci-platform"
								class="w-full max-w-80"
								placeholder={m.ci_choose_platform()}
							/>
							<Select.Content>
								{#each platformOptions as o (o.value)}
									<Select.Item value={o.value} label={o.label} />
								{/each}
							</Select.Content>
						</Select.Root>
						<p class="text-small text-muted-foreground">
							{#if !view.platforms.length}
								{m.ci_no_platform()}
							{:else}
								{m.ci_platform_hint()}
							{/if}
						</p>
					</div>

					<div class="grid gap-1.5">
						<Label for="ci-note">{m.ci_note()}</Label>
						<Input id="ci-note" autocomplete="off" maxlength={1000} bind:value={note} />
					</div>

					<FormError error={formError} />
					<div>
						<Button type="submit" variant="primary" pending={sending}>{m.ci_request_title()}</Button
						>
					</div>
				</form>
			</Section>
		{/if}

		<Section title={m.ci_requests()} id="ci-list-h">
			<Table
				label={m.ci_requests_label()}
				columns={COLUMNS}
				rows={view.requests}
				key={(r) => r.id}
				href={(r) => resolve('/projects/[id]/ci-access/[rid]', { id: data.id, rid: r.id })}
				rowLabel={(r) => r.repository}
			>
				{#snippet empty()}<EmptyState title={m.ci_requests_empty()} class="py-4" />{/snippet}
			</Table>
		</Section>

		<Section title={m.ci_principals()} id="ci-principals-h">
			<p class="mb-2 text-body text-muted-foreground">{m.ci_principals_intro()}</p>
			<Table
				label={m.ci_principals()}
				columns={PRINCIPALS}
				rows={view.service_principals}
				key={(p) => p.id}
			>
				{#snippet empty()}
					<EmptyState title={m.ci_principals_empty()} class="py-4" />
				{/snippet}
			</Table>
		</Section>
	</Page>

	<ActionDialog
		bind:open={withdrawOpen}
		title={m.ci_withdraw_title()}
		description={m.ci_withdraw_description()}
		submit={m.ci_withdraw_submit()}
		run={() => change(() => post(`${path}/requests/${acting!.id}/withdraw`), m.ci_withdrawn())}
	/>
	<ActionDialog
		bind:open={revokeOpen}
		title={m.ci_revoke_title({ repository: acting?.repository ?? m.ci_this_repository() })}
		description={m.ci_revoke_description()}
		submit={m.ci_revoke_submit()}
		danger
		reason=""
		run={(reason) =>
			change(() => post(`${path}/requests/${acting!.id}/revoke`, { reason }), m.ci_revoked())}
	/>
	<ActionDialog
		bind:open={limitOpen}
		title={m.ci_limit_title({
			name: limiting?.repository ?? limiting?.name ?? m.ci_this_principal()
		})}
		description={m.ci_limit_description()}
		submit={m.ci_limit_submit()}
		reason={m.ci_limit_reason()}
		ready={limitValid}
		run={saveLimit}
	>
		<div class="grid gap-1.5">
			<Label for="ci-limit">{m.ci_sessions_at_once()}</Label>
			<Input id="ci-limit" inputmode="numeric" autocomplete="off" bind:value={limit} />
			<p class="text-small text-muted-foreground">{m.ci_limit_range({ max: String(limitTop) })}</p>
		</div>
	</ActionDialog>
{/if}
