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
		capabilityLabel,
		decisionLabel,
		eventLabel,
		executionKind,
		executionStatus,
		inactiveText,
		missingText,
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
	import { when } from '#lib/messages.ts';
	import { labelOf } from '#lib/projects.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const detail = $derived(data.detail.ok ? data.detail.value : null);
	const request = $derived(detail?.request ?? null);
	const project = $derived(shell.projects.find((p) => p.id === data.id));
	const label = $derived(project ? labelOf(project, shell.projects) : m.common_project());
	const breadcrumbs = $derived([
		{ label, href: resolve('/projects/[id]', { id: data.id }) },
		{ label: m.nav_ci_access(), href: resolve('/projects/[id]/ci-access', { id: data.id }) }
	]);
	const path = $derived(`/api/projects/${q(data.id)}/ci-access/requests/${q(data.rid)}`);
	const status = $derived(request ? statusOf(request) : null);

	let withdrawOpen = $state(false);
	let revokeOpen = $state(false);

	const EXCHANGES: Column<CIExchange>[] = [
		{ id: 'when', label: m.ci_col_signed_in(), minWidth: 150, cell: exchangeCell },
		{
			id: 'run',
			label: m.ci_col_run(),
			format: (e) =>
				e.run_attempt && e.run_attempt !== '1'
					? m.ci_run_attempt({ run: e.run_id ?? '—', attempt: e.run_attempt })
					: (e.run_id ?? '—')
		},
		{
			id: 'event',
			label: m.ci_col_event(),
			from: 'sm',
			width: 140,
			format: (e) => e.event_name ?? '—'
		},
		{ id: 'state', label: m.ci_col_session(), from: 'sm', width: 90, format: sessionState }
	];
	const EXECUTIONS: Column<CIExecution>[] = [
		{ id: 'id', label: m.ci_col_execution(), minWidth: 120, cell: executionCell },
		{
			id: 'kind',
			label: m.ci_col_kind(),
			from: 'sm',
			width: 100,
			format: (e) => executionKind(e.kind)
		},
		{
			id: 'status',
			label: m.common_status(),
			width: 110,
			format: (e) => executionStatus(e.status)
		},
		{
			id: 'created',
			label: m.ci_col_started(),
			align: 'end',
			from: 'sm',
			format: (e) => when(e.created_at)
		}
	];

	function sessionState(e: CIExchange): string {
		if (e.revoked_at) return m.ci_session_ended();
		if (e.expires_at && new Date(e.expires_at) < new Date()) return m.ci_status_expired();
		return m.ci_session_open();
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
		title={m.ci_request_one()}
		breadcrumbs={breadcrumbs.slice(0, 1)}
	/>
{:else}
	<Page title={request.repository} {breadcrumbs} width="narrow">
		{#snippet actions()}
			{#if request.status === 'pending'}
				<Button size="bar" variant="quiet" onclick={() => (withdrawOpen = true)}
					>{m.ci_withdraw()}</Button
				>
			{:else if request.status === 'approved'}
				<Button
					size="bar"
					variant="quiet"
					class="text-destructive hover:text-destructive"
					onclick={() => (revokeOpen = true)}>{m.common_revoke()}</Button
				>
			{/if}
		{/snippet}

		<Properties label={m.ci_request_label()} class={WIDE_LABELS}>
			<Property label={m.common_status()}
				><StateMark state={status.tone} label={status.text} /></Property
			>
			<Property label={m.ci_repository()}>
				{request.repository}
				<span class="text-muted-foreground"
					>{m.ci_repository_ids({
						id: request.repository_id,
						owner: request.repository_owner_id
					})}</span
				>
			</Property>
			<Property label={m.ci_ref()} mono><span class="break-all">{request.ref}</span></Property>
			<Property label={m.ci_workflow_file()} mono>
				<span class="break-all">{request.workflow}</span>
			</Property>
			<Property label={m.ci_runs_when()} value={request.events.map(eventLabel).join(', ')} />
			<Property
				label={m.ci_workflow_can()}
				value={request.capabilities.map(capabilityLabel).join(', ')}
			/>
			<Property label={m.ci_col_requested()} value={when(request.created_at)} />
			{#if request.status === 'pending'}
				<Property label={m.ci_expires()} value={when(request.expires_at)} />
			{/if}
			{#if request.decided_at}
				<Property label={decisionLabel(request.status === 'revoked' ? 'approved' : request.status)}>
					{when(request.decided_at)}
					{#if request.decision_reason}
						<span class="w-full text-muted-foreground"
							>{m.ci_quoted({ text: request.decision_reason })}</span
						>
					{/if}
				</Property>
			{/if}
			{#if request.revoked_at}
				<Property label={m.ci_status_revoked()}>
					{when(request.revoked_at)}
					{#if request.revoke_reason}
						<span class="w-full text-muted-foreground"
							>{m.ci_quoted({ text: request.revoke_reason })}</span
						>
					{/if}
				</Property>
			{/if}
			{#if request.service_principal_id}
				<Property label={m.ci_principal()} mono>
					<span class="break-all">{request.service_principal_id}</span>
				</Property>
			{/if}
		</Properties>

		{#if request.status === 'pending'}
			<Notice class="mt-4">
				{m.ci_pending_notice()}
			</Notice>
		{:else if request.status === 'approved' && request.inactive_reason === 'not_enabled'}
			<Notice tone="warn" class="mt-4">
				{(detail.missing.length > 1 ? m.ci_off_now_other : m.ci_off_now_one)({
					missing: missingText(detail.missing)
				})}
			</Notice>
		{:else if request.status === 'approved' && request.inactive_reason}
			<Notice tone="warn" class="mt-4">{inactiveText(request.inactive_reason)}</Notice>
		{/if}

		{#if detail.workflow}
			<Section title={m.ci_workflow()} id="ci-workflow-h">
				<p class="mb-3 text-body text-muted-foreground">
					{m.ci_workflow_save({ path: detail.workflow.path, repository: request.repository })}
				</p>
				{#if detail.workflow.gateway === 'unpublished'}
					<Notice tone="warn" class="mb-3">
						{m.ci_unpublished()}
					</Notice>
				{/if}
				<CopyBlock label={m.ci_copy_workflow()} text={detail.workflow.yaml} />
				<p class="mt-2 text-small text-muted-foreground">
					{m.ci_guide()}
				</p>
			</Section>
		{/if}

		{#if request.service_principal_id}
			<Section title={m.ci_recent_sign_ins()} id="ci-ex-h">
				<Table
					label={m.ci_recent_sign_ins()}
					columns={EXCHANGES}
					rows={detail.exchanges}
					key={(e) => String(e.id)}
				>
					{#snippet empty()}<EmptyState title={m.ci_sign_ins_empty()} class="py-4" />{/snippet}
				</Table>
			</Section>
			<Section title={m.ci_recent_executions()} id="ci-exec-h">
				<Table
					label={m.ci_recent_executions()}
					columns={EXECUTIONS}
					rows={detail.executions}
					key={(e) => e.execution_id}
					href={(e) =>
						resolve('/projects/[id]/executions/[eid]', { id: data.id, eid: e.execution_id })}
					rowLabel={(e) => e.execution_id}
				>
					{#snippet empty()}<EmptyState title={m.ci_executions_empty()} class="py-4" />{/snippet}
				</Table>
			</Section>
		{/if}
	</Page>

	<ActionDialog
		bind:open={withdrawOpen}
		title={m.ci_withdraw_title()}
		description={m.ci_withdraw_description()}
		submit={m.ci_withdraw_submit()}
		run={() => change(() => post(`${path}/withdraw`), m.ci_withdrawn())}
	/>
	<ActionDialog
		bind:open={revokeOpen}
		title={m.ci_revoke_title({ repository: request.repository })}
		description={m.ci_revoke_description()}
		submit={m.ci_revoke_submit()}
		danger
		reason=""
		run={(reason) => change(() => post(`${path}/revoke`, { reason }), m.ci_revoked())}
	/>
{/if}
