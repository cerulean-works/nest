<script lang="ts">
	import { Button, EmptyState, Properties, Property, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { CAPABILITIES, EVENTS, MISSING, statusOf, type CIRequest } from '#lib/ci.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, when } from '#lib/messages.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const list = $derived(data.list);

	const columns = $derived<Column<CIRequest>[]>([
		{ id: 'request', label: 'Request', minWidth: 150, cell: requestCell },
		{ id: 'project', label: 'Project', from: 'sm', cell: projectCell },
		// Every request in the queue waits for approval: only the whole list says each one's state.
		...(data.status === 'all'
			? [{ id: 'status', label: 'Status', width: 160, cell: statusCell }]
			: []),
		{
			id: 'created',
			label: 'Requested',
			align: 'end',
			from: 'md',
			format: (r) => day(r.created_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 120, cell: actionsCell }
	]);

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

{#snippet requestCell(r: CIRequest)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{r.repository}</span>
		<span class="text-muted-foreground">
			{r.ref} · {r.workflow} · {r.capabilities.join(', ')}{r.platform_name
				? ` on ${r.platform_name}`
				: ''}
		</span>
	</span>
{/snippet}

{#snippet projectCell(r: CIRequest)}
	<span class="min-w-0 truncate" data-cell-hint>
		<a
			class="text-link underline-offset-4 hover:underline"
			href={resolve('/admin/projects/[id]', { id: r.project_id })}>{r.project_name}</a
		>
		<span class="text-muted-foreground">by {r.requested_by?.name ?? 'a former member'}</span>
	</span>
{/snippet}

{#snippet statusCell(r: CIRequest)}
	{@const s = statusOf(r)}
	<StateMark state={s.tone} label={s.text} />
{/snippet}

{#snippet actionsCell(r: CIRequest)}
	{#if r.status === 'pending'}
		<Button
			size="xs"
			variant="ghost"
			disabled={!list?.enabled}
			aria-label="Review and approve CI access for {r.repository}"
			onclick={() => {
				acting = r;
				approveOpen = true;
			}}>Approve</Button
		>
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label="Reject CI access for {r.repository}"
			onclick={() => {
				acting = r;
				rejectOpen = true;
			}}>Reject</Button
		>
	{:else if r.status === 'approved'}
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label="Revoke CI access for {r.repository}"
			onclick={() => {
				acting = r;
				revokeOpen = true;
			}}>Revoke</Button
		>
	{/if}
{/snippet}

{#if list}
	<Page title="CI access" breadcrumbs={[{ label: 'Platform', href: resolve('/admin') }]}>
		{#snippet toolbar()}
			<Button
				size="bar"
				variant={data.status === 'pending' ? 'quiet-on' : 'quiet'}
				href={resolve('/admin/ci-access')}
				aria-current={data.status === 'pending' ? 'page' : undefined}>Pending</Button
			>
			<Button
				size="bar"
				variant={data.status === 'all' ? 'quiet-on' : 'quiet'}
				href={`${resolve('/admin/ci-access')}?status=all`}
				aria-current={data.status === 'all' ? 'page' : undefined}>All</Button
			>
		{/snippet}

		<p class="mb-4 max-w-2xl text-body text-muted-foreground">
			Project Owners and Admins ask to let a GitHub Actions workflow run work in their Project.
			Approving creates its service principal, trust policy and grant in one step, exactly as
			<code class="font-mono text-small">nest-db service-principal</code> would. Revoking ends it at its
			next request.
		</p>
		{#if !list.enabled}
			<Notice tone="warn" class="mb-4 max-w-2xl">
				CI access isn’t enabled on this Nest: {list.missing.map((m) => MISSING[m]).join(' and ')}
				{list.missing.length > 1 ? 'are' : 'is'} off, so nothing can be approved. Rejecting and revoking
				still work.
			</Notice>
		{/if}

		<Table label="CI access requests" {columns} rows={list.requests} key={(r) => r.id}>
			{#snippet empty()}
				<EmptyState
					title={data.status === 'pending'
						? 'No requests are waiting'
						: 'No CI access requests yet'}
					class="py-4"
				/>
			{/snippet}
		</Table>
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
			<Properties label="Request">
				<Property label="Project" value={acting.project_name} />
				<Property label="Requested by">
					{acting.requested_by?.name ?? 'a former member'}, {when(acting.created_at)}
				</Property>
				<Property label="Repository">
					{acting.repository}
					<span class="w-full text-small text-muted-foreground">
						ID {acting.repository_id}, owner ID {acting.repository_owner_id}
					</span>
				</Property>
				<Property label="Branch or tag" mono><span class="break-all">{acting.ref}</span></Property>
				<Property label="Workflow" mono><span class="break-all">{acting.workflow}</span></Property>
				<Property label="Events" value={acting.events.map((e) => EVENTS[e] ?? e).join(', ')} />
				<Property
					label="Capabilities"
					value={acting.capabilities.map((c) => CAPABILITIES[c] ?? c).join(', ')}
				/>
				<Property label="Platform" value={acting.platform_name ?? 'None (Project only)'} />
				{#if acting.note}<Property label="Note" value={`“${acting.note}”`} />{/if}
			</Properties>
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
