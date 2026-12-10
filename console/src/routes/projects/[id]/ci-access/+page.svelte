<script lang="ts">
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
	import CopyBlock from '#lib/components/CopyBlock.svelte';
	import DataTable, { type Column, ROW_LINK } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import NativeSelect from '#lib/components/project/NativeSelect.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { change } from '#lib/change.ts';
	import { day } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const view = $derived(data.ci.ok ? data.ci.value : null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const trail = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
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

	const repoValid = $derived(REPOSITORY.test(repository.trim()));
	const command = $derived(ghCommand(view?.gh_command ?? '', repository.trim()));
	const platformNeeded = $derived(needsPlatform(capabilities));
	const platformOptions = $derived([
		{ value: '', label: platformNeeded ? 'Choose a Platform' : 'None' },
		...(view?.platforms ?? []).map((p) => ({ value: p.id, label: p.display_name }))
	]);
	$effect(() => {
		// The only granted Platform is the obvious choice.
		if (view && view.platforms.length === 1 && !platform) platform = view.platforms[0].id;
	});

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
		if (platformNeeded && !platform) return 'run capabilities need a Platform';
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
		} catch (failure) {
			formError = refusal(failure);
		} finally {
			sending = false;
		}
	}

	// ---- The list --------------------------------------------------------------------------

	const COLUMNS: Column[] = [
		{ id: 'repository', label: 'Repository', fill: true },
		{ id: 'status', label: 'Status' },
		{ id: 'capabilities', label: 'Can', from: 'md' },
		{ id: 'created', label: 'Requested', align: 'end', from: 'sm' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];

	let acting = $state<CIRequest | null>(null);
	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	// ---- Session limits --------------------------------------------------------------------

	const PRINCIPALS: Column[] = [
		{ id: 'principal', label: 'Service principal', fill: true },
		{ id: 'sessions', label: 'Sessions at once', align: 'end' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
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

{#if !data.ci.ok || !view}
	<Unavailable why={data.ci.ok ? 'missing' : data.ci.why} title="CI access" {trail} />
{:else}
	<Page title="CI access" {trail} width="narrow">
		<div class="mb-6 grid gap-2 text-[13px] text-muted-foreground">
			<p>
				Let a GitHub Actions workflow run work in this Project, signed in as its own service
				principal: no person’s account and no stored secret. You ask here; a platform administrator
				approves. Until then the request grants nothing.
			</p>
		</div>

		{#if !view.enabled}
			<div class="mb-6">
				<Callout tone="warn">
					CI access isn’t enabled on this Nest: {view.missing.map((m) => MISSING[m]).join(' and ')}
					{view.missing.length > 1 ? 'are' : 'is'} off. Requests can’t be made or approved until the operator
					turns {view.missing.length > 1 ? 'them' : 'it'} on.
				</Callout>
			</div>
		{/if}

		{#if view.enabled}
			<Section
				title="Request CI access"
				lead={`One repository, branch or tag, and workflow file. A request waits ${view.request_ttl_days} days for approval, then expires.`}
				id="ci-new-h"
			>
				<form class="grid gap-4" onsubmit={submit} novalidate>
					<div class="grid gap-1.5">
						<label for="ci-repo" class="text-[13px] font-medium">Repository</label>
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
								<Button
									type="button"
									variant="outline"
									pending={looking}
									disabled={!repoValid}
									onclick={lookup}>Look up IDs</Button
								>
							{/if}
						</div>
						<p class="text-xs text-muted-foreground">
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
							<p class="text-[13px]">
								Run this with the GitHub CLI and paste the two numbers it prints:
							</p>
							<CopyBlock label="GitHub CLI command" lines={[command]} />
						</div>
					{/if}
					<div class="grid gap-3 sm:grid-cols-2">
						<div class="grid gap-1.5">
							<label for="ci-repo-id" class="text-[13px] font-medium">Repository ID</label>
							<Input
								id="ci-repo-id"
								inputmode="numeric"
								autocomplete="off"
								placeholder={view.lookup_available ? 'From GitHub' : 'e.g. 123456789'}
								bind:value={repositoryId}
							/>
						</div>
						<div class="grid gap-1.5">
							<label for="ci-owner-id" class="text-[13px] font-medium">Owner ID</label>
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
							<label for="ci-ref" class="text-[13px] font-medium">Branch or tag</label>
							<Input id="ci-ref" required autocomplete="off" spellcheck="false" bind:value={ref} />
							<p class="text-xs text-muted-foreground">
								refs/heads/&lt;branch&gt; or refs/tags/&lt;tag&gt;
							</p>
						</div>
						<div class="grid gap-1.5">
							<label for="ci-workflow" class="text-[13px] font-medium">Workflow file</label>
							<Input
								id="ci-workflow"
								required
								autocomplete="off"
								spellcheck="false"
								bind:value={workflow}
							/>
							<p class="text-xs text-muted-foreground">Its path in the repository.</p>
						</div>
					</div>

					<fieldset class="grid gap-1.5">
						<legend class="mb-1 text-[13px] font-medium">Runs when</legend>
						{#each view.events as e (e)}
							<label class="flex items-center gap-2 text-[13px]">
								<input type="checkbox" value={e} bind:group={events} />
								{EVENTS[e] ?? e}
							</label>
						{/each}
						<p class="text-xs text-muted-foreground">
							Pull requests never can: code from a fork must not run with this Project’s access.
						</p>
						{#if eventRefWarning(events, ref.trim())}
							<p class="text-xs text-state-preempting">
								{eventRefWarning(events, ref.trim())}
							</p>
						{/if}
					</fieldset>

					<fieldset class="grid gap-1.5">
						<legend class="mb-1 text-[13px] font-medium">The workflow can</legend>
						{#each view.capabilities as c (c)}
							<label class="flex items-center gap-2 text-[13px]">
								<input type="checkbox" value={c} bind:group={capabilities} />
								{CAPABILITIES[c] ?? c} <span class="text-muted-foreground">({c})</span>
							</label>
						{/each}
					</fieldset>

					<div class="grid gap-1.5">
						<label for="ci-platform" class="text-[13px] font-medium">Platform</label>
						<NativeSelect
							id="ci-platform"
							class="max-w-[20rem]"
							bind:value={platform}
							options={platformOptions}
						/>
						<p class="text-xs text-muted-foreground">
							{#if !view.platforms.length}
								No Platform is granted to this Project yet, so it can only ask to read the Project.
							{:else}
								Runs go to this Platform only. Reading the Project needs none.
							{/if}
						</p>
					</div>

					<div class="grid gap-1.5">
						<label for="ci-note" class="text-[13px] font-medium">Note for the approver</label>
						<Input id="ci-note" autocomplete="off" maxlength={1000} bind:value={note} />
					</div>

					<FormError error={formError} />
					<div><Button type="submit" pending={sending}>Request CI access</Button></div>
				</form>
			</Section>
		{/if}

		<Section title="Requests" id="ci-list-h">
			<DataTable
				label="CI access requests"
				columns={COLUMNS}
				rows={view.requests}
				key={(r: CIRequest) => r.id}
			>
				{#snippet cell(r: CIRequest, col: string)}
					{@const s = statusOf(r)}
					{#if col === 'repository'}
						<a
							class={ROW_LINK}
							href={resolve('/projects/[id]/ci-access/[rid]', { id: data.id, rid: r.id })}
							>{r.repository}</a
						>
						<span class="block truncate text-xs text-muted-foreground">{r.ref} · {r.workflow}</span>
					{:else if col === 'status'}
						<Status tone={s.tone}>{s.text}</Status>
					{:else if col === 'capabilities'}
						{r.capabilities.join(', ')}
					{:else if col === 'created'}
						{day(r.created_at)}
					{:else if r.status === 'pending'}
						<Button
							size="xs"
							variant="ghost"
							class="relative z-10"
							aria-label="Withdraw the request for {r.repository}"
							onclick={() => {
								acting = r;
								withdrawOpen = true;
							}}>Withdraw</Button
						>
					{:else if r.status === 'approved'}
						<Button
							size="xs"
							variant="ghost"
							class="relative z-10 text-destructive"
							aria-label="Revoke CI access for {r.repository}"
							onclick={() => {
								acting = r;
								revokeOpen = true;
							}}>Revoke</Button
						>
					{/if}
				{/snippet}
				{#snippet empty()}No CI access requests yet.{/snippet}
			</DataTable>
		</Section>

		<Section
			title="Service principals"
			lead="Each workflow run holds a session until it expires, ten minutes unless the operator changed it. A run that signs in while all are held is refused."
			id="ci-principals-h"
		>
			<DataTable
				label="Service principals"
				columns={PRINCIPALS}
				rows={view.service_principals}
				key={(p: CIPrincipal) => p.id}
			>
				{#snippet cell(p: CIPrincipal, col: string)}
					{#if col === 'principal'}
						{p.repository ?? p.name}
						<span class="block truncate text-xs text-muted-foreground">
							{p.shared
								? 'Also in another Project: the operator changes its limit'
								: p.repository
									? p.name
									: (p.description ?? 'Added by the operator')}
						</span>
					{:else if col === 'sessions'}
						{p.max_active_sessions}
					{:else if !p.shared}
						<Button
							size="xs"
							variant="ghost"
							aria-label="Change the session limit of {p.repository ?? p.name}"
							onclick={() => {
								limiting = p;
								limit = String(p.max_active_sessions);
								limitOpen = true;
							}}>Change</Button
						>
					{/if}
				{/snippet}
				{#snippet empty()}No service principal can act in this Project yet.{/snippet}
			</DataTable>
		</Section>
	</Page>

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
		description="Its access to this Project ends at the workflow’s next request. This can’t be undone: make a new request to allow it again."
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
		description="It applies from the next sign-in. Sessions already open are not ended."
		submit="Save limit"
		reason="Concurrent workflow runs"
		ready={limitValid}
		run={saveLimit}
	>
		<div class="grid gap-1.5">
			<label for="ci-limit" class="text-[13px] font-medium">Sessions at once</label>
			<Input id="ci-limit" inputmode="numeric" autocomplete="off" bind:value={limit} />
			<p class="text-xs text-muted-foreground">1 to {limitTop}.</p>
		</div>
	</ActionDialog>
{/if}
