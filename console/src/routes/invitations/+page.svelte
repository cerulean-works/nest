<script lang="ts">
	import { post } from '#lib/api.ts';
	import ConfirmDialog from '#lib/components/ConfirmDialog.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import Callout from '#lib/components/project/Callout.svelte';
	import SignedOutGate from '#lib/components/project/SignedOutGate.svelte';
	import { change } from '#lib/change.ts';
	import { day, describe, title } from '#lib/messages.ts';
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
			await change(() => post(`/api/invitations/${i.id}/accept`), `You joined ${i.project_name}.`);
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
				decision === 'accept' ? `You joined ${p.project_name}.` : 'Invitation declined.'
			);
			preview = null;
			link = '';
		} catch (failure) {
			joinError = (failure as Error).message;
		} finally {
			checking = false;
		}
	}

	const COLUMNS: Column[] = [
		{ id: 'project', label: 'Project', fill: true },
		{ id: 'role', label: 'Role' },
		{ id: 'by', label: 'Invited by', from: 'sm' },
		{ id: 'expires', label: 'Expires', align: 'end', from: 'md' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];
</script>

{#if !data.read.ok && data.read.why === 'signedOut'}
	<SignedOutGate />
{:else}
	<Page title="Invitations" width="narrow">
		<p class="text-[13px] text-muted-foreground">
			Joining a Project gives you a role in it. It grants no HPC, Slurm or Provider account.
		</p>

		<Section title="Pending" id="pending-h">
			{#if !data.read.ok}
				<Callout tone="bad"
					>Your invitations couldn’t be loaded. Reload the page to try again.</Callout
				>
			{:else}
				<DataTable
					label="Your pending invitations"
					columns={COLUMNS}
					rows={invitations}
					key={(i: MyInvitation) => String(i.id)}
				>
					{#snippet cell(i: MyInvitation, col: string)}
						{#if col === 'project'}
							<span class="font-medium">{i.project_name}</span>
						{:else if col === 'role'}
							{title(i.role)}
						{:else if col === 'by'}
							{i.invited_by_name || '—'}
						{:else if col === 'expires'}
							{day(i.expires_at)}
						{:else}
							<span class="inline-flex gap-1">
								<Button
									size="xs"
									aria-label="Accept invitation to {i.project_name}"
									pending={busy === String(i.id)}
									onclick={() => accept(i)}>Accept</Button
								>
								<Button
									size="xs"
									variant="ghost"
									aria-label="Decline invitation to {i.project_name}"
									onclick={() => {
										declining = i;
										declineOpen = true;
									}}>Decline</Button
								>
							</span>
						{/if}
					{/snippet}
					{#snippet empty()}No pending invitations for your verified email address.{/snippet}
				</DataTable>
				<div class="mt-2"><FormError {error} /></div>
			{/if}
		</Section>

		<Section title="Join with a link" id="join-h">
			<form class="grid gap-3" onsubmit={review}>
				<div class="grid gap-1.5">
					<label for="join-link" class="text-[13px] font-medium">Invitation link</label>
					<Input
						id="join-link"
						required
						autocomplete="off"
						spellcheck="false"
						class="font-mono"
						placeholder="https://…/invite#token=…"
						bind:value={link}
					/>
					<p class="text-xs text-muted-foreground">
						Paste the link from your invitation email or the Invite Link you were given.
					</p>
				</div>
				<FormError error={joinError} />
				{#if preview}
					<Callout>
						<p>
							Join <strong class="font-medium">{preview.project_name}</strong> as {title(
								preview.role
							)}?
						</p>
						<div class="mt-2 flex gap-2">
							<Button size="sm" type="button" pending={checking} onclick={() => decide('accept')}
								>Accept</Button
							>
							<Button size="sm" type="button" variant="outline" onclick={() => decide('decline')}
								>Decline</Button
							>
						</div>
					</Callout>
				{:else}
					<div>
						<Button type="submit" variant="outline" pending={checking}>Review invitation</Button>
					</div>
				{/if}
			</form>
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={declineOpen}
		title="Decline this invitation?"
		description="You won’t join {declining?.project_name ??
			'the Project'}. Its admins can invite you again."
		confirm="Decline"
		danger={false}
		run={() =>
			change(() => post(`/api/invitations/${declining!.id}/decline`), 'Invitation declined.')}
	/>
{/if}
