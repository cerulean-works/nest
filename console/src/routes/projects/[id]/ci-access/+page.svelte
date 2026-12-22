<script lang="ts">
	import {
		Button,
		Checkbox,
		CopyBlock,
		Dialog,
		DropdownMenu,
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
		CAPABILITIES,
		EVENTS,
		ghCommand,
		MISSING,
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
	import type { Snippet } from 'svelte';
	import { pageActions } from '#lib/page-actions.svelte.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const view = $derived(data.ci.ok ? data.ci.value : null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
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
	let requestOpen = $state(false);
	pageActions(
		() => `${label} CI access`,
		() =>
			view?.enabled
				? [
						{
							id: 'request',
							label: 'Request CI access',
							icon: 'plus',
							keys: 'C',
							keywords: ['github', 'workflow'],
							run: () => (requestOpen = true)
						}
					]
				: []
	);
	let formError = $state<string | null>(null);
	/** GitHub's answer, or the command to run when the server couldn't ask. */
	let looked = $state<{ repository: string; found: boolean; command: string } | null>(null);
	let looking = $state(false);
	/** Shown once the server says it needs the IDs pasted. */
	let askIds = $state(false);

	const repoValid = $derived(REPOSITORY.test(repository.trim()));
	const command = $derived(ghCommand(view?.gh_command ?? '', repository.trim()));
	const platformNeeded = $derived(needsPlatform(capabilities));
	/** The menu's word for no Platform: a select can't hold an empty value. */
	const NONE = 'none';
	const platformOptions = $derived([
		...(platformNeeded ? [] : [{ value: NONE, label: 'None' }]),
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
		if (!repoValid) return 'repository must be owner/name';
		if (repositoryId && !NUMERIC_ID.test(repositoryId.trim()))
			return 'repository_id must be a GitHub numeric ID';
		if (ownerId && !NUMERIC_ID.test(ownerId.trim()))
			return 'repository_owner_id must be a GitHub numeric ID';
		if (!REF.test(ref.trim())) return 'refs must be refs/heads/<branch> or refs/tags/<tag>';
		if (!WORKFLOW.test(workflow.trim())) return 'workflows must be .github/workflows/<file>.yml';
		if (!events.length) return 'event_names must name at least one event';
		if (!capabilities.length) return 'Choose at least one capability';
		if (platformNeeded && !platform) return 'run capabilities need a platform';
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
				return 'GitHub couldn’t be asked for this repository’s IDs. Run the command below and paste them.';
			}
			if (cause.code === 'ci_access_disabled')
				return 'CI access isn’t enabled on this Nest, so nothing was requested.';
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
				'CI access requested. A platform administrator approves it.'
			);
			note = '';
			requestOpen = false;
		} catch (failure) {
			formError = refusal(failure);
		} finally {
			sending = false;
		}
	}

	// ---- The list --------------------------------------------------------------------------

	const COLUMNS: Column<CIRequest>[] = [
		{ id: 'repository', label: 'Repository', minWidth: 150, cell: requestCell },
		{ id: 'status', label: 'Status', width: 160, cell: statusCell },
		{
			id: 'created',
			label: 'Requested',
			align: 'end',
			from: 'sm',
			format: (r) => day(r.created_at)
		},
		{ id: 'actions', label: '', align: 'end', width: 48, cell: requestActions }
	];

	let acting = $state<CIRequest | null>(null);
	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	// ---- Session limits --------------------------------------------------------------------

	const PRINCIPALS: Column<CIPrincipal>[] = [
		{ id: 'principal', label: 'Service principal', minWidth: 160, cell: principalCell },
		{
			id: 'sessions',
			label: 'Sessions at once',
			align: 'end',
			format: (p) => String(p.max_active_sessions)
		},
		{ id: 'actions', label: '', align: 'end', width: 48, cell: principalActions }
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
			'Session limit changed.'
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

{#snippet rowMenu(name: string, items: Snippet)}
	<DropdownMenu.Root>
		<DropdownMenu.Trigger
			variant="ghost"
			size="icon-xs"
			icon="ellipsis"
			class="opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 aria-expanded:opacity-100 pointer-coarse:opacity-100"
			aria-label="Actions for {name}"
		/>
		<DropdownMenu.Content align="end" class="min-w-44">{@render items()}</DropdownMenu.Content>
	</DropdownMenu.Root>
{/snippet}

{#snippet requestActions(r: CIRequest)}
	{#if r.status === 'pending'}
		{#snippet items()}
			<DropdownMenu.Item
				icon="x"
				onSelect={() => {
					acting = r;
					withdrawOpen = true;
				}}>Withdraw…</DropdownMenu.Item
			>
		{/snippet}
		{@render rowMenu(r.repository, items)}
	{:else if r.status === 'approved'}
		{#snippet items()}
			<DropdownMenu.Item
				icon="x"
				variant="destructive"
				onSelect={() => {
					acting = r;
					revokeOpen = true;
				}}>Revoke…</DropdownMenu.Item
			>
		{/snippet}
		{@render rowMenu(r.repository, items)}
	{/if}
{/snippet}

{#snippet principalCell(p: CIPrincipal)}
	<span class="min-w-0 truncate" data-cell-hint>
		{p.repository ?? p.name}
		<span class="text-muted-foreground">
			{p.shared
				? 'Also in another project: the operator changes its limit'
				: p.repository
					? p.name
					: (p.description ?? 'Added by the operator')}
		</span>
	</span>
{/snippet}

{#snippet principalActions(p: CIPrincipal)}
	{#if !p.shared}
		{#snippet items()}
			<DropdownMenu.Item
				icon="pencil"
				onSelect={() => {
					limiting = p;
					limit = String(p.max_active_sessions);
					limitOpen = true;
				}}>Change session limit…</DropdownMenu.Item
			>
		{/snippet}
		{@render rowMenu(p.repository ?? p.name, items)}
	{/if}
{/snippet}

{#if !data.ci.ok || !view}
	<Unavailable why={data.ci.ok ? 'missing' : data.ci.why} title="CI access" {breadcrumbs} />
{:else}
	<Page title="CI access" {breadcrumbs} width="narrow">
		{#snippet actions()}
			{#if view.enabled}
				<Button variant="primary" size="bar" icon="plus" onclick={() => (requestOpen = true)}>
					Request access
				</Button>
			{/if}
		{/snippet}

		{#if !view.enabled}
			<Notice tone="warn" class="mb-4">
				CI access isn’t enabled on this Nest: {view.missing.map((m) => MISSING[m]).join(' and ')}
				{view.missing.length > 1 ? 'are' : 'is'} off. Requests can’t be made or approved until the operator
				turns {view.missing.length > 1 ? 'them' : 'it'} on.
			</Notice>
		{/if}

		<Section title="Requests" id="ci-list-h">
			<Table
				label="CI access requests"
				columns={COLUMNS}
				rows={view.requests}
				key={(r) => r.id}
				href={(r) => resolve('/projects/[id]/ci-access/[rid]', { id: data.id, rid: r.id })}
				rowLabel={(r) => r.repository}
			>
				{#snippet empty()}
					<EmptyState
						title="No CI access requests yet"
						description="A GitHub Actions workflow signs in as its own service principal once a platform administrator approves its request."
						class="py-4"
					/>
				{/snippet}
			</Table>
		</Section>

		<Section title="Service principals" id="ci-principals-h">
			<Table
				label="Service principals"
				columns={PRINCIPALS}
				rows={view.service_principals}
				key={(p) => p.id}
			>
				{#snippet empty()}
					<EmptyState title="No service principal can act in this project yet" class="py-4" />
				{/snippet}
			</Table>
		</Section>
	</Page>

	<Dialog.Root bind:open={requestOpen}>
		<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
			<Dialog.Header>
				<Dialog.Title>Request CI access</Dialog.Title>
				<Dialog.Description>
					A platform administrator approves it. Until then it grants nothing, and after {view.request_ttl_days}
					days it expires.
				</Dialog.Description>
			</Dialog.Header>
			<form class="grid gap-4" onsubmit={submit} novalidate>
				<div class="grid gap-1.5">
					<Label for="ci-repo">Repository</Label>
					<div class="flex gap-2">
						<Input
							id="ci-repo"
							required
							autocomplete="off"
							spellcheck="false"
							placeholder="owner/name"
							bind:value={repository}
							oninput={() => {
								looked = null;
								repositoryId = '';
								ownerId = '';
							}}
						/>
						{#if view.lookup_available}
							<Button pending={looking} disabled={!repoValid} onclick={lookup}>Look up IDs</Button>
						{/if}
					</div>
					<p class="text-small text-muted-foreground">
						{#if looked?.found}
							GitHub’s numeric IDs for {looked.repository} are filled in below.
						{:else}
							Nest trusts GitHub’s numeric repository and owner IDs, which don’t change when a
							repository is renamed or moved.
						{/if}
					</p>
				</div>

				{#if askIds || !view.lookup_available || (looked && !looked.found)}
					<div class="grid gap-2">
						<p class="text-body">
							Run this with the GitHub CLI and paste the two numbers it prints:
						</p>
						<CopyBlock label="Copy: GitHub CLI command" text={command} />
					</div>
				{/if}
				<div class="grid gap-3 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for="ci-repo-id">Repository ID</Label>
						<Input
							id="ci-repo-id"
							inputmode="numeric"
							autocomplete="off"
							placeholder={view.lookup_available ? 'From GitHub' : 'e.g. 123456789'}
							bind:value={repositoryId}
						/>
					</div>
					<div class="grid gap-1.5">
						<Label for="ci-owner-id">Owner ID</Label>
						<Input
							id="ci-owner-id"
							inputmode="numeric"
							autocomplete="off"
							placeholder={view.lookup_available ? 'From GitHub' : 'e.g. 987654321'}
							bind:value={ownerId}
						/>
					</div>
				</div>

				<div class="grid gap-3 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for="ci-ref">Branch or tag</Label>
						<Input id="ci-ref" required autocomplete="off" spellcheck="false" bind:value={ref} />
						<p class="text-small text-muted-foreground">
							refs/heads/&lt;branch&gt; or refs/tags/&lt;tag&gt;
						</p>
					</div>
					<div class="grid gap-1.5">
						<Label for="ci-workflow">Workflow file</Label>
						<Input
							id="ci-workflow"
							required
							autocomplete="off"
							spellcheck="false"
							bind:value={workflow}
						/>
						<p class="text-small text-muted-foreground">Its path in the repository.</p>
					</div>
				</div>

				<fieldset class="grid justify-items-start gap-2">
					<legend class="mb-2 text-body font-medium">Runs when</legend>
					{#each view.events as e (e)}
						<Label class="font-normal">
							<Checkbox
								bind:checked={
									() => events.includes(e), (on) => (events = toggled(view.events, events, e, on))
								}
							/>
							{EVENTS[e] ?? e}
						</Label>
					{/each}
					<p class="text-small text-muted-foreground">
						Pull requests never can: code from a fork must not run with this project’s access.
					</p>
					{#if eventRefWarning(events, ref.trim())}
						<p class="text-small text-state-preempting">
							{eventRefWarning(events, ref.trim())}
						</p>
					{/if}
				</fieldset>

				<fieldset class="grid justify-items-start gap-2">
					<legend class="mb-2 text-body font-medium">The workflow can</legend>
					{#each view.capabilities as c (c)}
						<Label class="font-normal">
							<Checkbox
								bind:checked={
									() => capabilities.includes(c),
									(on) => (capabilities = toggled(view.capabilities, capabilities, c, on))
								}
							/>
							<span>
								{CAPABILITIES[c] ?? c} <span class="text-muted-foreground">({c})</span>
							</span>
						</Label>
					{/each}
				</fieldset>

				<div class="grid gap-1.5">
					<Label for="ci-platform">Platform</Label>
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
							placeholder="Choose a platform"
						/>
						<Select.Content>
							{#each platformOptions as o (o.value)}
								<Select.Item value={o.value} label={o.label} />
							{/each}
						</Select.Content>
					</Select.Root>
					<p class="text-small text-muted-foreground">
						{#if !view.platforms.length}
							No platform is granted to this project yet, so it can only ask to read the project.
						{:else}
							Runs go to this platform only. Reading the project needs none.
						{/if}
					</p>
				</div>

				<div class="grid gap-1.5">
					<Label for="ci-note">Note for the approver</Label>
					<Input id="ci-note" autocomplete="off" maxlength={1000} bind:value={note} />
				</div>

				<FormError error={formError} />
				<Dialog.Footer>
					<Dialog.Close>Cancel</Dialog.Close>
					<Button type="submit" variant="primary" pending={sending}>Request CI access</Button>
				</Dialog.Footer>
			</form>
		</Dialog.Content>
	</Dialog.Root>

	<ActionDialog
		bind:open={withdrawOpen}
		title="Withdraw this request?"
		description="It won’t be approved. You can make a new request at any time."
		submit="Withdraw request"
		run={() => change(() => post(`${path}/requests/${acting!.id}/withdraw`), 'Request withdrawn.')}
	/>
	<ActionDialog
		bind:open={revokeOpen}
		title="Revoke CI access for {acting?.repository ?? 'this repository'}?"
		description="Its access to this project ends at the workflow’s next request. This can’t be undone: make a new request to allow it again."
		submit="Revoke access"
		danger
		reason=""
		run={(reason) =>
			change(() => post(`${path}/requests/${acting!.id}/revoke`, { reason }), 'CI access revoked.')}
	/>
	<ActionDialog
		bind:open={limitOpen}
		title="Change the session limit of {limiting?.repository ??
			limiting?.name ??
			'this principal'}?"
		description="Each workflow run holds a session until it expires; a sign-in while all are held is refused. A change applies from the next sign-in."
		submit="Save limit"
		reason="Concurrent workflow runs"
		ready={limitValid}
		run={saveLimit}
	>
		<div class="grid gap-1.5">
			<Label for="ci-limit">Sessions at once</Label>
			<Input id="ci-limit" inputmode="numeric" autocomplete="off" bind:value={limit} />
			<p class="text-small text-muted-foreground">1 to {limitTop}.</p>
		</div>
	</ActionDialog>
{/if}
