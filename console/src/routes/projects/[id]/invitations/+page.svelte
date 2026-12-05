<script lang="ts">
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import ConfirmDialog from '#lib/components/ConfirmDialog.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import NativeSelect from '#lib/components/project/NativeSelect.svelte';
	import { ROLE_HINT, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import { change } from '#lib/change.ts';
	import { day, title } from '#lib/messages.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { InviteLink, ProjectInvitation } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const project = $derived(data.project.ok ? data.project.value : null);
	const label = $derived(
		project
			? labelOf({ id: project.id, name: project.name, role: project.role ?? '' }, shell.projects)
			: ''
	);
	const trail = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const invitations = $derived(data.lists?.ok ? data.lists.value[0].invitations : []);
	const links = $derived(data.lists?.ok ? data.lists.value[1].invite_links : []);
	const path = $derived(`/api/projects/${q(data.id)}`);

	// The one secret the server shows once, whichever form made it.
	// Kept with the Project it was made for: the page is reused when another Project's opens, and a
	// request still in flight must not show its link there.
	let made = $state<{ id: string; label: string; link: string; lead?: string } | null>(null);
	const shown = $derived(made?.id === data.id ? made : null);

	// Email invitations.
	let email = $state('');
	let role = $state('member');
	let send = $state(true);
	let inviting = $state(false);
	let inviteError = $state<string | null>(null);

	async function invite(ev: SubmitEvent) {
		const forId = data.id;
		ev.preventDefault();
		const address = email.trim();
		inviting = true;
		inviteError = null;
		try {
			const r = await change(
				() =>
					post<{ link: string; emailed: boolean }>(`${path}/invitations`, {
						email: address,
						role,
						send_email: send
					}),
				(r) => (r.emailed ? 'Invitation sent.' : 'Invitation created.')
			);
			made = {
				id: forId,
				label: 'Invitation link',
				link: r.link,
				lead: r.emailed ? `Invitation emailed to ${address}.` : `Invitation created for ${address}.`
			};
			email = '';
		} catch (failure) {
			inviteError = (failure as Error).message;
		} finally {
			inviting = false;
		}
	}

	async function resend(i: ProjectInvitation) {
		const forId = data.id;
		try {
			const r = await change(
				() => post<{ link: string; emailed: boolean }>(`${path}/invitations/${i.id}/resend`),
				'Invitation renewed.'
			);
			made = {
				id: forId,
				label: 'New invitation link',
				link: r.link,
				lead: `Renewed for ${i.email}.`
			};
		} catch (failure) {
			inviteError = (failure as Error).message;
		}
	}

	let revoking = $state<ProjectInvitation | null>(null);
	let revokeOpen = $state(false);

	// Invite Links.
	let linkRole = $state('viewer');
	let uses = $state(1);
	let creating = $state(false);
	let linkError = $state<string | null>(null);

	async function createLink(ev: SubmitEvent) {
		const forId = data.id;
		ev.preventDefault();
		creating = true;
		linkError = null;
		try {
			const r = await change(
				() =>
					post<{ link: string }>(`${path}/invite-links`, {
						role: linkRole,
						max_uses: Number(uses)
					}),
				'Invite Link created.'
			);
			made = { id: forId, label: 'Invite Link', link: r.link };
		} catch (failure) {
			linkError = (failure as Error).message;
		} finally {
			creating = false;
		}
	}

	let closing = $state<InviteLink | null>(null);
	let closeOpen = $state(false);

	const INVITES: Column[] = [
		{ id: 'email', label: 'Email', fill: true },
		{ id: 'role', label: 'Role' },
		{ id: 'status', label: 'Status', from: 'sm' },
		{ id: 'expires', label: 'Expires', align: 'end', from: 'md' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];
	const LINKS: Column[] = [
		{ id: 'role', label: 'Role', fill: true },
		{ id: 'used', label: 'Used', align: 'end' },
		{ id: 'status', label: 'Status', from: 'sm' },
		{ id: 'expires', label: 'Expires', align: 'end', from: 'md' },
		{ id: 'actions', label: 'Actions', quiet: true, align: 'end' }
	];
</script>

{#if !data.project.ok}
	<Unavailable why={data.project.why} />
{:else if !manager || (data.lists && !data.lists.ok)}
	<Unavailable
		why={data.lists && !data.lists.ok && data.lists.why !== 'refused' ? data.lists.why : 'refused'}
		title="Invitations"
		{trail}
	/>
{:else}
	<Page title="Invitations" {trail} width="narrow">
		{#if shown}
			<div class="mb-6"><ShownOnce label={shown.label} link={shown.link} lead={shown.lead} /></div>
		{/if}

		<Section
			title="Email invitations"
			lead="They accept by signing in with the Google account of that address. Joining grants a Project role only, never HPC access."
			id="inv-h"
		>
			<form class="grid gap-3" onsubmit={invite}>
				<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
					<div class="grid gap-1.5">
						<label for="inv-email" class="text-[13px] font-medium">Email</label>
						<Input
							id="inv-email"
							type="email"
							required
							autocomplete="off"
							spellcheck="false"
							placeholder="ada@example.org"
							bind:value={email}
						/>
					</div>
					<div class="grid gap-1.5">
						<label for="inv-role" class="text-[13px] font-medium">Role</label>
						<NativeSelect id="inv-role" bind:value={role} options={ROLE_OPTIONS} />
					</div>
				</div>
				<p class="text-xs text-muted-foreground">{ROLE_HINT}</p>
				<label class="flex items-center gap-2 text-[13px]">
					<input type="checkbox" bind:checked={send} />
					Email the invitation (otherwise copy the link and send it yourself)
				</label>
				<FormError error={inviteError} />
				<div><Button type="submit" pending={inviting}>Invite</Button></div>
			</form>

			<h3 class="mt-6 mb-1 text-[13px] font-medium">Pending</h3>
			<DataTable
				label="Pending email invitations"
				columns={INVITES}
				rows={invitations}
				key={(i: ProjectInvitation) => String(i.id)}
			>
				{#snippet cell(i: ProjectInvitation, col: string)}
					{#if col === 'email'}
						{i.email}
					{:else if col === 'role'}
						{title(i.role)}
					{:else if col === 'status'}
						{i.delivery ? `${title(i.status)} (email ${i.delivery.status})` : title(i.status)}
					{:else if col === 'expires'}
						{day(i.expires_at)}
					{:else}
						<span class="inline-flex gap-1">
							<Button
								size="xs"
								variant="ghost"
								aria-label="Resend invitation to {i.email}"
								onclick={() => resend(i)}>Resend</Button
							>
							<Button
								size="xs"
								variant="ghost"
								class="text-destructive"
								aria-label="Revoke invitation to {i.email}"
								onclick={() => {
									revoking = i;
									revokeOpen = true;
								}}>Revoke</Button
							>
						</span>
					{/if}
				{/snippet}
				{#snippet empty()}No pending invitations.{/snippet}
			</DataTable>
		</Section>

		<Section
			title="Invite Links"
			lead="Anyone with the link who signs in can join, up to the number of uses."
			id="links-h"
		>
			<form class="grid gap-3" onsubmit={createLink}>
				<div class="grid gap-3 sm:grid-cols-[10rem_8rem]">
					<div class="grid gap-1.5">
						<label for="link-role" class="text-[13px] font-medium">Role</label>
						<NativeSelect id="link-role" bind:value={linkRole} options={ROLE_OPTIONS} />
					</div>
					<div class="grid gap-1.5">
						<label for="link-uses" class="text-[13px] font-medium">Uses</label>
						<Input id="link-uses" type="number" min={1} max={1000} required bind:value={uses} />
					</div>
				</div>
				<p class="text-xs text-muted-foreground">
					How many people can join with this link, 1 to 1000.
				</p>
				<FormError error={linkError} />
				<div><Button type="submit" pending={creating}>Create Invite Link</Button></div>
			</form>

			<h3 class="mt-6 mb-1 text-[13px] font-medium">Active</h3>
			<DataTable
				label="Invite Links"
				columns={LINKS}
				rows={links}
				key={(l: InviteLink) => String(l.id)}
			>
				{#snippet cell(l: InviteLink, col: string)}
					{#if col === 'role'}
						{title(l.role)}
					{:else if col === 'used'}
						{l.use_count} / {l.max_uses}
					{:else if col === 'status'}
						{title(l.status)}
					{:else if col === 'expires'}
						{day(l.expires_at)}
					{:else}
						<Button
							size="xs"
							variant="ghost"
							class="text-destructive"
							aria-label="Revoke Invite Link for {title(
								l.role
							)}, {l.use_count} of {l.max_uses} used"
							onclick={() => {
								closing = l;
								closeOpen = true;
							}}>Revoke</Button
						>
					{/if}
				{/snippet}
				{#snippet empty()}No active Invite Links.{/snippet}
			</DataTable>
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={revokeOpen}
		title="Revoke this invitation?"
		description="The link sent to {revoking?.email ??
			'them'} stops working. They can be invited again."
		confirm="Revoke invitation"
		run={() =>
			change(() => post(`${path}/invitations/${revoking!.id}/revoke`), 'Invitation revoked.')}
	/>
	<ConfirmDialog
		bind:open={closeOpen}
		title="Revoke this Invite Link?"
		description="Nobody else can join with it. People who already joined keep their role."
		confirm="Revoke link"
		run={() =>
			change(() => post(`${path}/invite-links/${closing!.id}/revoke`), 'Invite Link revoked.')}
	/>
{/if}
