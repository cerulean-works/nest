<script lang="ts">
	import {
		Button,
		ConfirmDialog,
		EmptyState,
		FormError,
		Input,
		Label,
		Section
	} from '@cerulean-works/ui';
	import { post } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import Rich from '#lib/components/Rich.svelte';
	import { roleLabel } from '#lib/components/project/roles.ts';
	import { day, describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { MyInvitation } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const invitations = $derived(data.read.ok ? data.read.value.invitations : []);

	let busy = $state<string | null>(null);
	let error = $state<string | null>(null);

	async function accept(i: MyInvitation) {
		busy = String(i.id);
		error = null;
		try {
			await change(
				() => post(`/api/invitations/${i.id}/accept`),
				m.invite_joined({ project: i.project_name })
			);
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			busy = null;
		}
	}

	let declining = $state<MyInvitation | null>(null);
	let declineOpen = $state(false);

	// Joining with a link: the token, from a pasted link or on its own.
	function tokenOf(raw: string): string {
		const text = raw.trim();
		const match = /[#&?]token=([^&]+)/.exec(text);
		try {
			return match ? decodeURIComponent(match[1]) : text;
		} catch {
			return text;
		}
	}

	let link = $state('');
	let checking = $state(false);
	let joinError = $state<string | null>(null);
	let preview = $state<{ token: string; project_name: string; role: string } | null>(null);

	async function review(ev: SubmitEvent) {
		ev.preventDefault();
		const token = tokenOf(link);
		checking = true;
		joinError = null;
		preview = null;
		try {
			const found = await post<{ project_name: string; role: string }>('/api/invitations/preview', {
				token
			});
			preview = { token, project_name: found.project_name, role: found.role };
		} catch (failure) {
			joinError = describe(failure);
		} finally {
			checking = false;
		}
	}

	async function decide(decision: 'accept' | 'decline') {
		if (!preview) return;
		const p = preview;
		checking = true;
		joinError = null;
		try {
			await change(
				() => post('/api/invitations/redeem', { token: p.token, decision }),
				decision === 'accept' ? m.invite_joined({ project: p.project_name }) : m.invite_declined()
			);
			preview = null;
			link = '';
		} catch (failure) {
			joinError = (failure as Error).message;
		} finally {
			checking = false;
		}
	}

	const COLUMNS: Column<MyInvitation>[] = [
		{ id: 'project', label: m.common_project(), minWidth: 160, cell: projectCell },
		{ id: 'role', label: m.common_role(), width: 110, format: (i) => roleLabel(i.role) },
		{
			id: 'by',
			label: m.invite_col_invited_by(),
			from: 'sm',
			format: (i) => i.invited_by_name || ''
		},
		{
			id: 'expires',
			label: m.invite_col_expires(),
			from: 'md',
			align: 'end',
			format: (i) => day(i.expires_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 150, cell: actionsCell }
	];
</script>

{#snippet projectCell(i: MyInvitation)}
	<span class="min-w-0 truncate font-medium" data-cell-hint>{i.project_name}</span>
{/snippet}

{#snippet actionsCell(i: MyInvitation)}
	<Button
		size="xs"
		variant="primary"
		aria-label={m.invite_accept_to({ project: i.project_name })}
		pending={busy === String(i.id)}
		onclick={() => accept(i)}>{m.invite_accept()}</Button
	>
	<Button
		size="xs"
		variant="ghost"
		aria-label={m.invite_decline_to({ project: i.project_name })}
		onclick={() => {
			declining = i;
			declineOpen = true;
		}}>{m.invite_decline()}</Button
	>
{/snippet}

{#if !data.read.ok && data.read.why === 'signedOut'}
	<SignedOutGate />
{:else}
	<Page title={m.nav_invitations()} width="narrow">
		<p class="text-body text-muted-foreground">
			{m.invite_intro()}
		</p>

		<Section title={m.invite_pending()} id="pending-h">
			{#if !data.read.ok}
				<EmptyState
					tone="error"
					icon="cloud-off"
					title={m.invite_load_failed()}
					description={m.invite_load_failed_help()}
				/>
			{:else}
				<Table
					label={m.invite_yours_table()}
					columns={COLUMNS}
					rows={invitations}
					key={(i) => String(i.id)}
				>
					{#snippet empty()}
						<EmptyState title={m.invite_none_yours()} class="py-4" />
					{/snippet}
				</Table>
				<div class="mt-2"><FormError {error} /></div>
			{/if}
		</Section>

		<Section title={m.invite_join_section()} id="join-h">
			<form class="grid gap-3" onsubmit={review}>
				<div class="grid gap-1.5">
					<Label for="join-link">{m.invite_link_label()}</Label>
					<Input
						id="join-link"
						required
						autocomplete="off"
						spellcheck="false"
						class="font-mono"
						placeholder={m.invite_join_placeholder()}
						bind:value={link}
					/>
					<p class="text-small text-muted-foreground">
						{m.invite_join_hint()}
					</p>
				</div>
				<FormError error={joinError} />
				{#if preview}
					<div class="grid gap-2 text-body" role="status">
						<p>
							<Rich
								message={m.invite_join_question}
								code={{ project: preview.project_name }}
								values={{ role: roleLabel(preview.role) }}
								as="span"
								codeClass="font-medium"
							/>
						</p>
						<div class="flex gap-2">
							<Button
								size="sm"
								type="button"
								variant="primary"
								pending={checking}
								onclick={() => decide('accept')}>{m.invite_accept()}</Button
							>
							<Button size="sm" type="button" onclick={() => decide('decline')}
								>{m.invite_decline()}</Button
							>
						</div>
					</div>
				{:else}
					<div>
						<Button type="submit" pending={checking}>{m.invite_review()}</Button>
					</div>
				{/if}
			</form>
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={declineOpen}
		title={m.invite_decline_title()}
		description={m.invite_decline_description({
			project: declining?.project_name ?? m.invite_the_project()
		})}
		confirmLabel={m.invite_decline()}
		cancelLabel={m.common_cancel()}
		onconfirm={() =>
			change(() => post(`/api/invitations/${declining!.id}/decline`), m.invite_declined())}
	/>
{/if}
