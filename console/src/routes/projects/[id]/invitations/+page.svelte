<script lang="ts">
	import {
		Button,
		Checkbox,
		ConfirmDialog,
		DataTable,
		EmptyState,
		FormError,
		Input,
		Label,
		listKeys,
		Section,
		Select,
		type DataTableColumn
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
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
	const breadcrumbs = $derived([{ label, href: resolve('/projects/[id]', { id: data.id }) }]);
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

	const INVITES: DataTableColumn<ProjectInvitation>[] = [
		{ id: 'email', label: 'Email', minWidth: 160, format: (i) => i.email },
		{ id: 'role', label: 'Role', width: 110, format: (i) => title(i.role) },
		{
			id: 'status',
			label: 'Status',
			format: (i) =>
				i.delivery ? `${title(i.status)} (email ${i.delivery.status})` : title(i.status)
		},
		{ id: 'expires', label: 'Expires', align: 'end', format: (i) => day(i.expires_at) },
		{ id: 'actions', label: '', align: 'end', minWidth: 140, cell: inviteActions }
	];
	const LINKS: DataTableColumn<InviteLink>[] = [
		{ id: 'role', label: 'Role', format: (l) => title(l.role) },
		{ id: 'used', label: 'Used', align: 'end', format: (l) => `${l.use_count} / ${l.max_uses}` },
		{ id: 'status', label: 'Status', width: 110, format: (l) => title(l.status) },
		{ id: 'expires', label: 'Expires', align: 'end', format: (l) => day(l.expires_at) },
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: linkActions }
	];
</script>

{#snippet inviteActions(i: ProjectInvitation)}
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
{/snippet}

{#snippet linkActions(l: InviteLink)}
	<Button
		size="xs"
		variant="ghost"
		class="text-destructive"
		aria-label="Revoke Invite Link for {title(l.role)}, {l.use_count} of {l.max_uses} used"
		onclick={() => {
			closing = l;
			closeOpen = true;
		}}>Revoke</Button
	>
{/snippet}

{#snippet roles(id: string, value: string, set: (role: string) => void)}
	<Select.Root type="single" bind:value={() => value, set} items={ROLE_OPTIONS}>
		<Select.Trigger {id} class="w-full" />
		<Select.Content>
			{#each ROLE_OPTIONS as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
		</Select.Content>
	</Select.Root>
{/snippet}

{#if !data.project.ok}
	<Unavailable why={data.project.why} />
{:else if !manager || (data.lists && !data.lists.ok)}
	<Unavailable
		why={data.lists && !data.lists.ok && data.lists.why !== 'refused' ? data.lists.why : 'refused'}
		title="Invitations"
		{breadcrumbs}
	/>
{:else}
	<Page title="Invitations" {breadcrumbs} width="narrow">
		{#if shown}
			<div class="mb-6"><ShownOnce label={shown.label} link={shown.link} lead={shown.lead} /></div>
		{/if}

		<Section title="Email invitations" id="inv-h">
			<form class="grid gap-3" onsubmit={invite}>
				<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
					<div class="grid gap-1.5">
						<Label for="inv-email">Email</Label>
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
						<Label for="inv-role">Role</Label>
						{@render roles('inv-role', role, (r) => (role = r))}
					</div>
				</div>
				<p class="text-small text-muted-foreground">{ROLE_HINT}</p>
				<Label>
					<Checkbox bind:checked={send} />
					Email the invitation (otherwise copy the link and send it yourself)
				</Label>
				<FormError error={inviteError} />
				<div><Button type="submit" variant="primary" pending={inviting}>Invite</Button></div>
			</form>

			<h3 class="mt-6 mb-1 text-body font-medium">Pending</h3>
			<DataTable
				label="Pending email invitations"
				columns={INVITES}
				rows={invitations}
				key={(i) => String(i.id)}
				{@attach listKeys()}
			>
				{#snippet empty()}<EmptyState title="No pending invitations" class="py-4" />{/snippet}
			</DataTable>
		</Section>

		<Section title="Invite Links" id="links-h">
			<form class="grid gap-3" onsubmit={createLink}>
				<div class="grid gap-3 sm:grid-cols-[10rem_8rem]">
					<div class="grid gap-1.5">
						<Label for="link-role">Role</Label>
						{@render roles('link-role', linkRole, (r) => (linkRole = r))}
					</div>
					<div class="grid gap-1.5">
						<Label for="link-uses">Uses</Label>
						<Input id="link-uses" type="number" min={1} max={1000} required bind:value={uses} />
					</div>
				</div>
				<p class="text-small text-muted-foreground">
					How many people can join with this link, 1 to 1000.
				</p>
				<FormError error={linkError} />
				<div>
					<Button type="submit" variant="primary" pending={creating}>Create Invite Link</Button>
				</div>
			</form>

			<h3 class="mt-6 mb-1 text-body font-medium">Active</h3>
			<DataTable
				label="Invite Links"
				columns={LINKS}
				rows={links}
				key={(l) => String(l.id)}
				{@attach listKeys()}
			>
				{#snippet empty()}<EmptyState title="No active Invite Links" class="py-4" />{/snippet}
			</DataTable>
		</Section>
	</Page>

	<ConfirmDialog
		bind:open={revokeOpen}
		title="Revoke this invitation?"
		description="The link sent to {revoking?.email ??
			'them'} stops working. They can be invited again."
		confirmLabel="Revoke invitation"
		danger
		onconfirm={() =>
			change(() => post(`${path}/invitations/${revoking!.id}/revoke`), 'Invitation revoked.')}
	/>
	<ConfirmDialog
		bind:open={closeOpen}
		title="Revoke this Invite Link?"
		description="Nobody else can join with it. People who already joined keep their role."
		confirmLabel="Revoke link"
		danger
		onconfirm={() =>
			change(() => post(`${path}/invite-links/${closing!.id}/revoke`), 'Invite Link revoked.')}
	/>
{/if}
