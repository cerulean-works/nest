<script lang="ts">
	import { Button, EmptyState, Properties, Property, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { ApiError, q } from '#lib/api.ts';
	import { capabilityLabel, eventLabel, missingText, statusOf, type CIRequest } from '#lib/ci.ts';
	import { adminChange } from '#lib/components/admin/admin.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Rich from '#lib/components/Rich.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const list = $derived(data.list);

	const columns = $derived<Column<CIRequest>[]>([
		{ id: 'request', label: m.ci_request_label(), minWidth: 150, cell: requestCell },
		{ id: 'project', label: m.common_project(), from: 'sm', cell: projectCell },
		// Every request in the queue waits for approval: only the whole list says each one's state.
		...(data.status === 'all'
			? [{ id: 'status', label: m.common_status(), width: 160, cell: statusCell }]
			: []),
		{
			id: 'created',
			label: m.ci_col_requested(),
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
					throw new Error(m.ci_refusal_disabled_approve(), { cause: failure });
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
			{r.ref} · {r.workflow} · {r.platform_name
				? m.ci_on_platform({
						capabilities: r.capabilities.join(', '),
						platform: r.platform_name
					})
				: r.capabilities.join(', ')}
		</span>
	</span>
{/snippet}

{#snippet projectCell(r: CIRequest)}
	<span class="min-w-0 truncate" data-cell-hint>
		<a
			class="text-link underline-offset-4 hover:underline"
			href={resolve('/admin/projects/[id]', { id: r.project_id })}>{r.project_name}</a
		>
		<span class="text-muted-foreground"
			>{m.ci_by({ name: r.requested_by?.name ?? m.ci_former_member() })}</span
		>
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
			aria-label={m.ci_approve_aria({ repository: r.repository })}
			onclick={() => {
				acting = r;
				approveOpen = true;
			}}>{m.ci_approve()}</Button
		>
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label={m.ci_reject_aria({ repository: r.repository })}
			onclick={() => {
				acting = r;
				rejectOpen = true;
			}}>{m.ci_reject()}</Button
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

{#if list}
	<Page
		title={m.nav_ci_access()}
		breadcrumbs={[{ label: m.nav_platform(), href: resolve('/admin') }]}
	>
		{#snippet toolbar()}
			<Button
				size="bar"
				variant={data.status === 'pending' ? 'quiet-on' : 'quiet'}
				href={resolve('/admin/ci-access')}
				aria-current={data.status === 'pending' ? 'page' : undefined}
				>{m.ci_filter_pending()}</Button
			>
			<Button
				size="bar"
				variant={data.status === 'all' ? 'quiet-on' : 'quiet'}
				href={`${resolve('/admin/ci-access')}?status=all`}
				aria-current={data.status === 'all' ? 'page' : undefined}>{m.ci_filter_all()}</Button
			>
		{/snippet}

		<p class="mb-4 max-w-2xl text-body text-muted-foreground">
			<Rich message={m.ci_admin_intro} code={{ command: 'nest-db service-principal' }} />
		</p>
		{#if !list.enabled}
			<Notice tone="warn" class="mb-4 max-w-2xl">
				{(list.missing.length > 1 ? m.ci_admin_disabled_other : m.ci_admin_disabled_one)({
					missing: missingText(list.missing)
				})}
			</Notice>
		{/if}

		<Table label={m.ci_requests_label()} {columns} rows={list.requests} key={(r) => r.id}>
			{#snippet empty()}
				<EmptyState
					title={data.status === 'pending' ? m.ci_queue_empty() : m.ci_requests_empty()}
					class="py-4"
				/>
			{/snippet}
		</Table>
	</Page>

	{#if acting}
		<ActionDialog
			bind:open={approveOpen}
			title={m.ci_approve_title({ repository: acting.repository })}
			description={m.ci_approve_description()}
			submit={m.ci_approve()}
			reason={m.ci_approve_reason()}
			run={(reason) => decide('approve', reason, m.ci_approved({ repository: acting!.repository }))}
		>
			<Properties label={m.ci_request_label()}>
				<Property label={m.common_project()} value={acting.project_name} />
				<Property label={m.ci_requested_by()}>
					{m.ci_name_when({
						name: acting.requested_by?.name ?? m.ci_former_member(),
						when: when(acting.created_at)
					})}
				</Property>
				<Property label={m.ci_repository()}>
					{acting.repository}
					<span class="w-full text-small text-muted-foreground">
						{m.ci_repository_ids_admin({
							id: acting.repository_id,
							owner: acting.repository_owner_id
						})}
					</span>
				</Property>
				<Property label={m.ci_ref()} mono><span class="break-all">{acting.ref}</span></Property>
				<Property label={m.ci_workflow()} mono
					><span class="break-all">{acting.workflow}</span></Property
				>
				<Property label={m.ci_events()} value={acting.events.map(eventLabel).join(', ')} />
				<Property
					label={m.ci_capabilities()}
					value={acting.capabilities.map(capabilityLabel).join(', ')}
				/>
				<Property
					label={m.nav_platform()}
					value={acting.platform_name ?? m.ci_platform_none_project()}
				/>
				{#if acting.note}<Property
						label={m.ci_note_label()}
						value={m.ci_quoted({ text: acting.note })}
					/>{/if}
			</Properties>
		</ActionDialog>
		<ActionDialog
			bind:open={rejectOpen}
			title={m.ci_reject_title({ repository: acting.repository })}
			description={m.ci_reject_description()}
			submit={m.ci_reject()}
			danger
			reason=""
			run={(reason) => decide('reject', reason, m.ci_rejected())}
		/>
		<ActionDialog
			bind:open={revokeOpen}
			title={m.ci_revoke_title({ repository: acting.repository })}
			description={m.ci_admin_revoke_description()}
			submit={m.ci_revoke_submit()}
			danger
			reason=""
			run={(reason) => decide('revoke', reason, m.ci_revoked())}
		/>
	{/if}
{/if}
