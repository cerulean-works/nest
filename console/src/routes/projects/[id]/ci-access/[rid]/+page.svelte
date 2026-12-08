<script lang="ts">
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import {
		CAPABILITIES,
		EVENTS,
		MISSING,
		statusOf,
		type CIExchange,
		type CIExecution
	} from '#lib/ci.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import CopyBlock from '#lib/components/CopyBlock.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Section from '#lib/components/Section.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { change } from '#lib/change.ts';
	import { title, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const detail = $derived(data.detail.ok ? data.detail.value : null);
	const request = $derived(detail?.request ?? null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const trail = $derived([
		{ label, href: resolve('/projects/[id]', { id: data.id }) },
		{ label: 'CI access', href: resolve('/projects/[id]/ci-access', { id: data.id }) }
	]);
	const path = $derived(`/api/projects/${q(data.id)}/ci-access/requests/${q(data.rid)}`);
	const status = $derived(request ? statusOf(request) : null);

	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	const EXCHANGES: Column[] = [
		{ id: 'when', label: 'Signed in', fill: true },
		{ id: 'run', label: 'Run' },
		{ id: 'event', label: 'Event', from: 'sm' },
		{ id: 'state', label: 'Session', from: 'md' }
	];
	const EXECUTIONS: Column[] = [
		{ id: 'id', label: 'Execution', fill: true },
		{ id: 'kind', label: 'Kind', from: 'sm' },
		{ id: 'status', label: 'Status' },
		{ id: 'created', label: 'Started', align: 'end', from: 'md' }
	];

	function sessionState(e: CIExchange): string {
		if (e.revoked_at) return 'Ended';
		if (e.expires_at && new Date(e.expires_at) < new Date()) return 'Expired';
		return 'Open';
	}
</script>

{#if !data.detail.ok || !detail || !request || !status}
	<Unavailable
		why={data.detail.ok ? 'missing' : data.detail.why}
		title="CI access request"
		trail={trail.slice(0, 1)}
	/>
{:else}
	<Page title={request.repository} {trail} width="narrow">
		{#snippet actions()}
			{#if request.status === 'pending'}
				<Button size="sm" variant="outline" onclick={() => (withdrawOpen = true)}>Withdraw</Button>
			{:else if request.status === 'approved'}
				<Button
					size="sm"
					variant="outline"
					class="text-destructive"
					onclick={() => (revokeOpen = true)}>Revoke</Button
				>
			{/if}
		{/snippet}

		<dl class="mb-8 grid grid-cols-[9rem_1fr] gap-x-4 gap-y-2 text-[13px]">
			<dt class="text-muted-foreground">Status</dt>
			<dd><Status tone={status.tone}>{status.text}</Status></dd>
			<dt class="text-muted-foreground">Repository</dt>
			<dd>
				{request.repository}
				<span class="text-muted-foreground"
					>(ID {request.repository_id}, owner {request.repository_owner_id})</span
				>
			</dd>
			<dt class="text-muted-foreground">Branch or tag</dt>
			<dd class="font-mono text-[12.5px]">{request.ref}</dd>
			<dt class="text-muted-foreground">Workflow file</dt>
			<dd class="font-mono text-[12.5px]">{request.workflow}</dd>
			<dt class="text-muted-foreground">Runs when</dt>
			<dd>{request.events.map((e) => EVENTS[e] ?? e).join(', ')}</dd>
			<dt class="text-muted-foreground">The workflow can</dt>
			<dd>{request.capabilities.map((c) => CAPABILITIES[c] ?? c).join(', ')}</dd>
			<dt class="text-muted-foreground">Requested</dt>
			<dd>{when(request.created_at)}</dd>
			{#if request.status === 'pending'}
				<dt class="text-muted-foreground">Expires</dt>
				<dd>{when(request.expires_at)}</dd>
			{/if}
			{#if request.decided_at}
				<dt class="text-muted-foreground">
					{title(request.status === 'revoked' ? 'approved' : request.status)}
				</dt>
				<dd>
					{when(request.decided_at)}{#if request.decision_reason}<span
							class="block text-muted-foreground">“{request.decision_reason}”</span
						>{/if}
				</dd>
			{/if}
			{#if request.revoked_at}
				<dt class="text-muted-foreground">Revoked</dt>
				<dd>
					{when(request.revoked_at)}{#if request.revoke_reason}<span
							class="block text-muted-foreground">“{request.revoke_reason}”</span
						>{/if}
				</dd>
			{/if}
			{#if request.service_principal_id}
				<dt class="text-muted-foreground">Service principal</dt>
				<dd class="font-mono text-[12.5px] break-all">{request.service_principal_id}</dd>
			{/if}
		</dl>

		{#if request.status === 'pending'}
			<Callout>Waiting for a platform administrator. Until it’s approved it grants nothing.</Callout
			>
		{:else if request.status === 'approved' && !request.effective}
			<Callout tone="warn"
				>Its service principal was revoked outside the Console, so GitHub Actions can no longer sign
				in with it.</Callout
			>
		{/if}

		{#if detail.workflow}
			<Section
				title="Workflow"
				lead={`Save this as ${detail.workflow.path} in ${request.repository}. It holds no secret: GitHub signs each run, and Nest checks the signature.`}
				id="ci-workflow-h"
			>
				{#if detail.workflow.gateway === 'unpublished'}
					<div class="mb-3">
						<Callout tone="warn"
							>This Nest doesn’t publish an address GitHub Actions can reach. Ask the operator for
							it, then fill in the line the file marks.</Callout
						>
					</div>
				{/if}
				<CopyBlock label="GitHub Actions workflow" lines={detail.workflow.yaml.split('\n')} />
				<p class="mt-3 text-xs text-muted-foreground">
					More in the “Run Nest from GitHub Actions” guide.
				</p>
			</Section>
		{:else if request.effective && !detail.enabled}
			<div class="mt-6">
				<Callout tone="warn">
					{detail.missing.map((m) => MISSING[m]).join(' and ')}
					{detail.missing.length > 1 ? 'are' : 'is'} off on this Nest now, so this access can’t be used.
				</Callout>
			</div>
		{/if}

		{#if request.service_principal_id}
			<Section title="Recent sign-ins" lead="Each run that signed in, newest first." id="ci-ex-h">
				<DataTable
					label="Recent sign-ins"
					columns={EXCHANGES}
					rows={detail.exchanges}
					key={(e: CIExchange) => e.id}
				>
					{#snippet cell(e: CIExchange, col: string)}
						{#if col === 'when'}
							{when(e.created_at)}
							{#if e.sha}<span class="block font-mono text-xs text-muted-foreground"
									>{e.sha.slice(0, 12)}</span
								>{/if}
						{:else if col === 'run'}
							{e.run_id ?? '—'}{#if e.run_attempt && e.run_attempt !== '1'}
								<span class="text-muted-foreground">(attempt {e.run_attempt})</span>{/if}
						{:else if col === 'event'}
							{e.event_name ?? '—'}
						{:else}
							{sessionState(e)}
						{/if}
					{/snippet}
					{#snippet empty()}No run has signed in yet.{/snippet}
				</DataTable>
			</Section>
			<Section
				title="Recent Executions"
				lead="Work this workflow started in this Project."
				id="ci-exec-h"
			>
				<DataTable
					label="Recent Executions"
					columns={EXECUTIONS}
					rows={detail.executions}
					key={(e: CIExecution) => e.execution_id}
				>
					{#snippet cell(e: CIExecution, col: string)}
						{#if col === 'id'}
							<span class="font-mono text-[12.5px]">{e.execution_id}</span>
						{:else if col === 'kind'}
							{title(e.kind)}
						{:else if col === 'status'}
							{title(e.status)}
						{:else}
							{when(e.created_at)}
						{/if}
					{/snippet}
					{#snippet empty()}No Executions yet.{/snippet}
				</DataTable>
			</Section>
		{/if}
	</Page>

	<ActionDialog
		bind:open={withdrawOpen}
		title="Withdraw this request?"
		description="It won’t be approved. You can make a new request at any time."
		submit="Withdraw request"
		run={() => change(() => post(`${path}/withdraw`), 'Request withdrawn.')}
	/>
	<ActionDialog
		bind:open={revokeOpen}
		title="Revoke CI access for {request.repository}?"
		description="Its service principal stops working at its next request, and its open sessions end. This can’t be undone: make a new request to allow it again."
		submit="Revoke access"
		danger
		reason=""
		run={(reason) => change(() => post(`${path}/revoke`, { reason }), 'CI access revoked.')}
	/>
{/if}
