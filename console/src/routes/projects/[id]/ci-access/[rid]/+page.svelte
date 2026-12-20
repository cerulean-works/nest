<script lang="ts">
	import {
		Button,
		CopyBlock,
		EmptyState,
		Properties,
		Property,
		Section,
		StateMark
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import {
		CAPABILITIES,
		EVENTS,
		INACTIVE,
		MISSING,
		statusOf,
		type CIExchange,
		type CIExecution
	} from '#lib/ci.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import { WIDE_LABELS } from '#lib/facts.ts';
	import { title, when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const detail = $derived(data.detail.ok ? data.detail.value : null);
	const request = $derived(detail?.request ?? null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : 'Project');
	const breadcrumbs = $derived([
		{ label, href: resolve('/projects/[id]', { id: data.id }) },
		{ label: 'CI access', href: resolve('/projects/[id]/ci-access', { id: data.id }) }
	]);
	const path = $derived(`/api/projects/${q(data.id)}/ci-access/requests/${q(data.rid)}`);
	const status = $derived(request ? statusOf(request) : null);

	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	const EXCHANGES: Column<CIExchange>[] = [
		{ id: 'when', label: 'Signed in', minWidth: 150, cell: exchangeCell },
		{
			id: 'run',
			label: 'Run',
			format: (e) =>
				(e.run_id ?? '—') +
				(e.run_attempt && e.run_attempt !== '1' ? ` (attempt ${e.run_attempt})` : '')
		},
		{ id: 'event', label: 'Event', from: 'sm', width: 140, format: (e) => e.event_name ?? '—' },
		{ id: 'state', label: 'Session', from: 'sm', width: 90, format: sessionState }
	];
	const EXECUTIONS: Column<CIExecution>[] = [
		{ id: 'id', label: 'Execution', minWidth: 120, cell: executionCell },
		{ id: 'kind', label: 'Kind', from: 'sm', width: 100, format: (e) => title(e.kind) },
		{ id: 'status', label: 'Status', width: 110, format: (e) => title(e.status) },
		{ id: 'created', label: 'Started', align: 'end', from: 'sm', format: (e) => when(e.created_at) }
	];

	function sessionState(e: CIExchange): string {
		if (e.revoked_at) return 'Ended';
		if (e.expires_at && new Date(e.expires_at) < new Date()) return 'Expired';
		return 'Open';
	}
</script>

{#snippet exchangeCell(e: CIExchange)}
	<span class="min-w-0 truncate" data-cell-hint>
		{when(e.created_at)}
		{#if e.sha}
			<span class="font-mono text-small text-muted-foreground">{e.sha.slice(0, 12)}</span>
		{/if}
	</span>
{/snippet}

{#snippet executionCell(e: CIExecution)}
	<span class="min-w-0 truncate font-mono text-small" data-cell-hint>{e.execution_id}</span>
{/snippet}

{#if !data.detail.ok || !detail || !request || !status}
	<Unavailable
		why={data.detail.ok ? 'missing' : data.detail.why}
		title="CI access request"
		breadcrumbs={breadcrumbs.slice(0, 1)}
	/>
{:else}
	<Page title={request.repository} {breadcrumbs} width="narrow">
		{#snippet actions()}
			{#if request.status === 'pending'}
				<Button size="bar" variant="quiet" onclick={() => (withdrawOpen = true)}>Withdraw</Button>
			{:else if request.status === 'approved'}
				<Button
					size="bar"
					variant="quiet"
					class="text-destructive hover:text-destructive"
					onclick={() => (revokeOpen = true)}>Revoke</Button
				>
			{/if}
		{/snippet}

		<Properties label="Request" class={WIDE_LABELS}>
			<Property label="Status"><StateMark state={status.tone} label={status.text} /></Property>
			<Property label="Repository">
				{request.repository}
				<span class="text-muted-foreground"
					>(ID {request.repository_id}, owner {request.repository_owner_id})</span
				>
			</Property>
			<Property label="Branch or tag" mono><span class="break-all">{request.ref}</span></Property>
			<Property label="Workflow file" mono>
				<span class="break-all">{request.workflow}</span>
			</Property>
			<Property label="Runs when" value={request.events.map((e) => EVENTS[e] ?? e).join(', ')} />
			<Property
				label="The workflow can"
				value={request.capabilities.map((c) => CAPABILITIES[c] ?? c).join(', ')}
			/>
			<Property label="Requested" value={when(request.created_at)} />
			{#if request.status === 'pending'}
				<Property label="Expires" value={when(request.expires_at)} />
			{/if}
			{#if request.decided_at}
				<Property label={title(request.status === 'revoked' ? 'approved' : request.status)}>
					{when(request.decided_at)}
					{#if request.decision_reason}
						<span class="w-full text-muted-foreground">“{request.decision_reason}”</span>
					{/if}
				</Property>
			{/if}
			{#if request.revoked_at}
				<Property label="Revoked">
					{when(request.revoked_at)}
					{#if request.revoke_reason}
						<span class="w-full text-muted-foreground">“{request.revoke_reason}”</span>
					{/if}
				</Property>
			{/if}
			{#if request.service_principal_id}
				<Property label="Service principal" mono>
					<span class="break-all">{request.service_principal_id}</span>
				</Property>
			{/if}
		</Properties>

		{#if request.status === 'pending'}
			<Notice class="mt-4">
				Waiting for a platform administrator. Until it’s approved it grants nothing.
			</Notice>
		{:else if request.status === 'approved' && request.inactive_reason === 'not_enabled'}
			<Notice tone="warn" class="mt-4">
				{detail.missing.map((m) => MISSING[m]).join(' and ')}
				{detail.missing.length > 1 ? 'are' : 'is'} off on this Nest now, so this access can’t be used.
			</Notice>
		{:else if request.status === 'approved' && request.inactive_reason}
			<Notice tone="warn" class="mt-4">{INACTIVE[request.inactive_reason]}</Notice>
		{/if}

		{#if detail.workflow}
			<Section title="Workflow" id="ci-workflow-h">
				<p class="mb-3 text-body text-muted-foreground">
					Save this as {detail.workflow.path} in {request.repository}. It holds no secret: GitHub
					signs each run, and Nest checks the signature.
				</p>
				{#if detail.workflow.gateway === 'unpublished'}
					<Notice tone="warn" class="mb-3">
						This Nest doesn’t publish an address GitHub Actions can reach. Ask the operator for it,
						then fill in the line the file marks.
					</Notice>
				{/if}
				<CopyBlock label="Copy: GitHub Actions workflow" text={detail.workflow.yaml} />
				<p class="mt-2 text-small text-muted-foreground">
					More in the “Run Nest from GitHub Actions” guide.
				</p>
			</Section>
		{/if}

		{#if request.service_principal_id}
			<Section title="Recent sign-ins" id="ci-ex-h">
				<Table
					label="Recent sign-ins"
					columns={EXCHANGES}
					rows={detail.exchanges}
					key={(e) => String(e.id)}
				>
					{#snippet empty()}<EmptyState title="No run has signed in yet" class="py-4" />{/snippet}
				</Table>
			</Section>
			<Section title="Recent Executions" id="ci-exec-h">
				<Table
					label="Recent Executions"
					columns={EXECUTIONS}
					rows={detail.executions}
					key={(e) => e.execution_id}
					href={(e) =>
						resolve('/projects/[id]/executions/[eid]', { id: data.id, eid: e.execution_id })}
					rowLabel={(e) => e.execution_id}
				>
					{#snippet empty()}<EmptyState title="No Executions yet" class="py-4" />{/snippet}
				</Table>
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
		description="Its access to this Project ends at the workflow’s next request. This can’t be undone: make a new request to allow it again."
		submit="Revoke access"
		danger
		reason=""
		run={(reason) => change(() => post(`${path}/revoke`, { reason }), 'CI access revoked.')}
	/>
{/if}
