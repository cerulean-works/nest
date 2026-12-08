<script lang="ts">
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { CAPABILITIES, EVENTS, MISSING, statusOf, type CIRequest } from '#lib/ci.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import Page from '#lib/components/Page.svelte';
	import Callout from '#lib/components/project/Callout.svelte';
	import Status from '#lib/components/Status.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { day, when } from '#lib/messages.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const list = $derived(data.list);

	const COLUMNS: Column[] = [
		{ id: 'request', label: 'Request', fill: true },
		{ id: 'project', label: 'Project', from: 'sm' },
		{ id: 'status', label: 'Status' },
		{ id: 'created', label: 'Requested', align: 'end', from: 'md' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];

	let acting = $state<CIRequest | null>(null);
	let approveOpen = $state(false);
	let rejectOpen = $state(false);
	let revokeOpen = $state(false);

	/** The server's own sentence for a refused change, where it gives one. */
	async function decide(action: 'approve' | 'reject' | 'revoke', reason: string, done: string) {
		const r = acting;
		if (!r) return;
		try {
			await adminChange(`/api/admin/ci-access/${q(r.id)}/${action}`, { reason }, done);
		} catch (failure) {
			const cause = (failure as Error).cause;
			if (cause instanceof ApiError) {
				if (cause.code === 'ci_access_disabled')
					throw new Error('CI access isn’t enabled on this Nest, so nothing was approved.', {
						cause: failure
					});
				const message = cause.body?.message;
				if (typeof message === 'string') throw new Error(message, { cause: failure });
			}
			throw failure;
		}
	}
</script>

{#if list}
	<Page title="CI access">
		{#snippet actions()}
			<div class="flex gap-1 text-[13px]">
				<Button
					size="sm"
					variant={data.status === 'pending' ? 'secondary' : 'ghost'}
					href={resolve('/admin/ci-access')}
					aria-current={data.status === 'pending' ? 'page' : undefined}>Pending</Button
				>
				<Button
					size="sm"
					variant={data.status === 'all' ? 'secondary' : 'ghost'}
					href={`${resolve('/admin/ci-access')}?status=all`}
					aria-current={data.status === 'all' ? 'page' : undefined}>All</Button
				>
			</div>
		{/snippet}

		<div class="mb-6 grid max-w-[44rem] gap-2 text-[13px] text-muted-foreground">
			<p>
				Project Owners and Admins ask to let a GitHub Actions workflow run work in their Project.
				Approving creates its service principal, trust policy and grant in one step, exactly as
				<code>nest-db service-principal</code> would. Revoking ends it at its next request.
			</p>
		</div>
		{#if !list.enabled}
			<div class="mb-6 max-w-[44rem]">
				<Callout tone="warn">
					CI access isn’t enabled on this Nest: {list.missing.map((m) => MISSING[m]).join(' and ')}
					{list.missing.length > 1 ? 'are' : 'is'} off, so nothing can be approved. Rejecting and revoking
					still work.
				</Callout>
			</div>
		{/if}

		<DataTable
			label="CI access requests"
			columns={COLUMNS}
			rows={list.requests}
			key={(r: CIRequest) => r.id}
		>
			{#snippet cell(r: CIRequest, col: string)}
				{@const s = statusOf(r)}
				{#if col === 'request'}
					<span class="font-medium">{r.repository}</span>
					<span class="block text-xs text-muted-foreground"
						>{r.ref} · {r.workflow} · {r.capabilities.join(', ')}{r.platform_name
							? ` on ${r.platform_name}`
							: ''}</span
					>
				{:else if col === 'project'}
					<a
						class="relative z-10 text-link underline-offset-3 hover:underline"
						href={resolve('/admin/projects/[id]', { id: r.project_id })}>{r.project_name}</a
					>
					<span class="block text-xs text-muted-foreground"
						>by {r.requested_by?.name ?? 'a former member'}</span
					>
				{:else if col === 'status'}
					<Status tone={s.tone}>{s.text}</Status>
				{:else if col === 'created'}
					{day(r.created_at)}
				{:else if r.status === 'pending'}
					<span class="inline-flex gap-1">
						<Button
							size="xs"
							variant="ghost"
							class="relative z-10"
							disabled={!list.enabled}
							aria-label="Review and approve CI access for {r.repository}"
							onclick={() => {
								acting = r;
								approveOpen = true;
							}}>Approve</Button
						>
						<Button
							size="xs"
							variant="ghost"
							class="relative z-10 text-destructive"
							aria-label="Reject CI access for {r.repository}"
							onclick={() => {
								acting = r;
								rejectOpen = true;
							}}>Reject</Button
						>
					</span>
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
			{#snippet empty()}
				{data.status === 'pending' ? 'No requests are waiting.' : 'No CI access requests yet.'}
			{/snippet}
		</DataTable>
	</Page>

	{#if acting}
		<ActionDialog
			bind:open={approveOpen}
			title="Approve CI access for {acting.repository}?"
			description="This creates a service principal that GitHub Actions runs matching every line below can sign in as, with these capabilities in this Project only."
			submit="Approve"
			reason="Approved CI access request"
			run={(reason) => decide('approve', reason, `CI access approved for ${acting!.repository}.`)}
		>
			<dl class="grid grid-cols-[8rem_1fr] gap-x-3 gap-y-1.5 text-[13px]">
				<dt class="text-muted-foreground">Project</dt>
				<dd>{acting.project_name}</dd>
				<dt class="text-muted-foreground">Requested by</dt>
				<dd>{acting.requested_by?.name ?? 'a former member'}, {when(acting.created_at)}</dd>
				<dt class="text-muted-foreground">Repository</dt>
				<dd>
					{acting.repository}
					<span class="block text-xs text-muted-foreground"
						>ID {acting.repository_id}, owner ID {acting.repository_owner_id}</span
					>
				</dd>
				<dt class="text-muted-foreground">Branch or tag</dt>
				<dd class="font-mono text-[12.5px] break-all">{acting.ref}</dd>
				<dt class="text-muted-foreground">Workflow</dt>
				<dd class="font-mono text-[12.5px] break-all">{acting.workflow}</dd>
				<dt class="text-muted-foreground">Events</dt>
				<dd>{acting.events.map((e) => EVENTS[e] ?? e).join(', ')}</dd>
				<dt class="text-muted-foreground">Capabilities</dt>
				<dd>{acting.capabilities.map((c) => CAPABILITIES[c] ?? c).join(', ')}</dd>
				<dt class="text-muted-foreground">Platform</dt>
				<dd>{acting.platform_name ?? 'None (Project only)'}</dd>
				{#if acting.note}
					<dt class="text-muted-foreground">Note</dt>
					<dd>“{acting.note}”</dd>
				{/if}
			</dl>
		</ActionDialog>
		<ActionDialog
			bind:open={rejectOpen}
			title="Reject CI access for {acting.repository}?"
			description="Nothing is created. The Project can make a new request."
			submit="Reject"
			danger
			reason=""
			run={(reason) => decide('reject', reason, 'Request rejected.')}
		/>
		<ActionDialog
			bind:open={revokeOpen}
			title="Revoke CI access for {acting.repository}?"
			description="Its service principal, trust policy and grant end now, with its open sessions: the next request it makes is refused. This can’t be undone."
			submit="Revoke access"
			danger
			reason=""
			run={(reason) => decide('revoke', reason, 'CI access revoked.')}
		/>
	{/if}
{/if}
