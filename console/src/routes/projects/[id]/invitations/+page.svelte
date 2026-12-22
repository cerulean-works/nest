<script lang="ts">
	import {
		EmptyState,
		Button,
		Checkbox,
		ConfirmDialog,
		CopyButton,
		Dialog,
		DropdownMenu,
		FormError,
		hint,
		Input,
		Label,
		Section,
		Select,
		toast
	} from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { post, q, type Shell } from '#lib/api.ts';
	import Page from '#lib/components/Page.svelte';
	import InviteeField from '#lib/components/project/InviteeField.svelte';
	import { ROLE_HINT, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import {
		MAX_BATCH,
		mergeAddresses,
		OUTCOME,
		splitAddresses,
		summarize,
		toRetry
	} from '#lib/invites.ts';
	import { day, title } from '#lib/messages.ts';
	import { labelOf, MANAGERS } from '#lib/projects.ts';
	import type { InviteLink, InviteOutcome, ProjectInvitation } from '#lib/types.ts';
	import { pageActions } from '#lib/page-actions.svelte.ts';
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

	// The secret the server shows once: an invitation's (Invite people) and an invite link's
	// (New invite link), each kept for its own dialog, so neither answer replaces the other.
	// Kept with the Project it was made for: the page is reused when another Project's opens, and a
	// request still in flight must not show its link there.
	let made = $state<{ id: string; label: string; link: string; lead?: string } | null>(null);
	const shown = $derived(made?.id === data.id ? made : null);
	let madeLink = $state<{ id: string; label: string; link: string } | null>(null);
	const shownLink = $derived(madeLink?.id === data.id ? madeLink : null);

	let inviteOpen = $state(false);
	let linkOpen = $state(false);
	pageActions(
		() => `${label} invitations`,
		// Only an Owner or Admin invites: others get no key and no rows.
		() =>
			manager
				? [
						{
							id: 'invite',
							label: 'Invite people',
							icon: 'user-plus',
							keys: 'C',
							keywords: ['email'],
							run: () => (inviteOpen = true)
						},
						{ id: 'new-link', label: 'New invite link', icon: 'link', run: () => (linkOpen = true) }
					]
				: []
	);
	// Closing a dialog lets its answer go: the next opening starts on the form, and a link shown
	// once is never shown again. An answer that lands while its dialog is closed is kept and shown
	// when it opens: at once, or after the other dialog closes (it never closes one showing a link).
	let wasInvite = false;
	let wasLink = false;
	$effect(() => {
		// Only this project's answer goes: another's, not yet shown, waits for its own page.
		if (wasInvite && !inviteOpen) {
			if (made?.id === data.id) made = null;
			if (outcome?.id === data.id) outcome = null;
			inviteError = null;
		}
		wasInvite = inviteOpen;
	});
	$effect(() => {
		if (wasLink && !linkOpen) {
			if (madeLink?.id === data.id) madeLink = null;
			linkError = null;
		}
		wasLink = linkOpen;
	});
	// The project each waiting answer was for: it opens only on that project's page.
	let inviteWaiting = $state<string | null>(null);
	let linkWaiting = $state<string | null>(null);
	$effect(() => {
		if (inviteWaiting === data.id && !linkOpen) {
			inviteWaiting = null;
			inviteOpen = true;
		}
		if (linkWaiting === data.id && !inviteOpen) {
			linkWaiting = null;
			linkOpen = true;
		}
	});

	// Email invitations: any number of addresses typed or pasted, all with one role.
	let email = $state('');
	let role = $state('member');
	let send = $state(true);
	let inviting = $state(false);
	let inviteError = $state<string | null>(null);
	const addresses = $derived(mergeAddresses(splitAddresses(email)));

	// A batch's outcome per address, kept with the Project it was for, like `made`.
	let outcome = $state<{ id: string; results: InviteOutcome[] } | null>(null);
	const results = $derived(outcome?.id === data.id ? outcome.results : null);

	async function invite(ev: SubmitEvent) {
		const forId = data.id;
		ev.preventDefault();
		const batch = addresses;
		inviteError = null;
		if (!batch.length) {
			inviteError = 'Enter at least one email address.';
			return;
		}
		if (batch.length > MAX_BATCH) {
			inviteError = `Invite at most ${MAX_BATCH} addresses at a time; this has ${batch.length}.`;
			return;
		}
		inviting = true;
		try {
			const r = await change(
				() =>
					post<{ results: InviteOutcome[] }>(`${path}/invitations/batch`, {
						emails: batch,
						role,
						send_email: send
					}),
				(r) => summarize(r.results)
			);
			// Links are shown once: an answer that lands after Cancel is shown rather than lost (on
			// the same project; another's page never shows it).
			if (forId === data.id && !inviteOpen) inviteWaiting = forId;
			const [only] = r.results;
			if (r.results.length === 1 && only.status === 'created' && only.link) {
				// One address: its link, shown once, as a single invitation always was.
				outcome = null;
				made = {
					id: forId,
					label: 'Invitation link',
					link: only.link,
					lead: only.emailed
						? `Invitation emailed to ${only.email}.`
						: `Invitation created for ${only.email}.`
				};
			} else {
				made = null;
				outcome = { id: forId, results: r.results };
			}
			// What's worth fixing or retrying stays in the field; the rest is done.
			email = toRetry(r.results).join('\n');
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
			inviteOpen = true;
		} catch (failure) {
			toast.error((failure as Error).message);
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
				'Invite link created.'
			);
			if (forId === data.id && !linkOpen) linkWaiting = forId;
			madeLink = { id: forId, label: 'Invite link', link: r.link };
		} catch (failure) {
			linkError = (failure as Error).message;
		} finally {
			creating = false;
		}
	}

	let closing = $state<InviteLink | null>(null);
	let closeOpen = $state(false);

	const INVITES: Column<ProjectInvitation>[] = [
		{ id: 'email', label: 'Email', minWidth: 160, format: (i) => i.email },
		{ id: 'role', label: 'Role', width: 110, format: (i) => title(i.role) },
		{
			id: 'delivery',
			label: 'Delivery',
			from: 'sm',
			format: (i) => (i.delivery ? `Email ${i.delivery.status}` : 'Link only')
		},
		{ id: 'expires', label: 'Expires', from: 'sm', align: 'end', format: (i) => day(i.expires_at) }
	];
	const RESULTS: Column<InviteOutcome>[] = [
		{ id: 'email', label: 'Email', minWidth: 140, format: (r) => r.email },
		{ id: 'outcome', label: 'Outcome', cell: outcomeCell },
		{ id: 'link', label: '', align: 'end', minWidth: 48, cell: resultLink }
	];
	const LINKS: Column<InviteLink>[] = [
		{ id: 'role', label: 'Role', format: (l) => title(l.role) },
		{ id: 'used', label: 'Used', align: 'end', format: (l) => `${l.use_count} / ${l.max_uses}` },
		{ id: 'status', label: 'Status', from: 'sm', width: 110, format: (l) => title(l.status) },
		{ id: 'expires', label: 'Expires', from: 'sm', align: 'end', format: (l) => day(l.expires_at) }
	];
</script>

{#snippet inviteActions(i: ProjectInvitation)}
	<DropdownMenu.Item icon="send" onSelect={() => resend(i)}>Resend</DropdownMenu.Item>
	<DropdownMenu.Separator />
	<DropdownMenu.Item
		icon="x"
		variant="destructive"
		onSelect={() => {
			revoking = i;
			revokeOpen = true;
		}}>Revoke…</DropdownMenu.Item
	>
{/snippet}

{#snippet outcomeCell(r: InviteOutcome)}
	<span
		class={['min-w-0 truncate', r.status !== 'created' && 'text-muted-foreground']}
		data-cell-hint
	>
		{r.status === 'created' && r.emailed ? 'Invited, email queued' : OUTCOME[r.status]}
	</span>
{/snippet}

{#snippet resultLink(r: InviteOutcome)}
	{#if r.link}
		<CopyButton text={r.link} label="Copy invitation link for {r.email}" size="icon-xs" />
	{/if}
{/snippet}

{#snippet linkActions(l: InviteLink)}
	<DropdownMenu.Item
		icon="x"
		variant="destructive"
		onSelect={() => {
			closing = l;
			closeOpen = true;
		}}>Revoke…</DropdownMenu.Item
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
	<Page title="Invitations" {breadcrumbs}>
		{#snippet actions()}
			<!-- On a phone only its icon, so the trail keeps room. -->
			<Button
				variant="quiet"
				size="bar"
				icon="link"
				aria-label="New invite link"
				onclick={() => (linkOpen = true)}
			>
				<span class="max-sm:hidden">New invite link</span>
			</Button>
			<Button variant="primary" size="bar" icon="plus" onclick={() => (inviteOpen = true)}>
				Invite people
			</Button>
		{/snippet}

		<Section title="Pending" id="inv-h">
			{#if invitations.length}
				<Table
					label="Pending email invitations"
					columns={INVITES}
					rows={invitations}
					key={(i) => String(i.id)}
					rowLabel={(i) => `the invitation to ${i.email}`}
					menu={inviteActions}
				/>
			{:else}
				<EmptyState compact title="No pending invitations" />
			{/if}
		</Section>

		<Section title="Invite links" id="links-h">
			{#if links.length}
				<Table
					label="Invite links"
					columns={LINKS}
					rows={links}
					key={(l) => String(l.id)}
					rowLabel={(l) => `the ${title(l.role)} invite link, ${l.use_count} of ${l.max_uses} used`}
					menu={linkActions}
				/>
			{:else}
				<EmptyState compact title="No active invite links" />
			{/if}
		</Section>
	</Page>

	<Dialog.Root bind:open={inviteOpen}>
		<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
			<Dialog.Header>
				<Dialog.Title>{shown && !results ? shown.label : 'Invite people'}</Dialog.Title>
			</Dialog.Header>
			{#if shown}
				<ShownOnce label={shown.label} link={shown.link} lead={shown.lead} />
				<Dialog.Footer><Dialog.Close>Done</Dialog.Close></Dialog.Footer>
			{:else if results}
				<Table label="Invitation results" columns={RESULTS} rows={results} key={(r) => r.email} />
				{#if results.some((r) => r.status === 'created')}
					<p class="text-small text-muted-foreground">
						Each link is shown only once: copy the ones you’ll send yourself now.
					</p>
				{/if}
				<Dialog.Footer>
					{#if results.some((r) => r.status === 'invalid' || r.status === 'rate_limited')}
						<Button variant="quiet" class="mr-auto" onclick={() => (outcome = null)}>
							Fix the rest
						</Button>
					{/if}
					<Dialog.Close>Done</Dialog.Close>
				</Dialog.Footer>
			{:else}
				<form class="grid gap-4" onsubmit={invite}>
					<div class="grid gap-3 sm:grid-cols-[1fr_9rem]">
						<InviteeField id="inv-email" bind:text={email} />
						<div class="grid content-start gap-1.5">
							<Label for="inv-role">
								<span {@attach hint(`${ROLE_HINT} Up to ${MAX_BATCH} addresses, one role.`)}
									>Role</span
								>
							</Label>
							{@render roles('inv-role', role, (r) => (role = r))}
						</div>
					</div>
					<Label>
						<Checkbox bind:checked={send} />
						Email the invitations
					</Label>
					<FormError error={inviteError} />
					<Dialog.Footer>
						<Dialog.Close>Cancel</Dialog.Close>
						<Button type="submit" variant="primary" pending={inviting}>
							{addresses.length > 1 ? `Invite ${addresses.length} people` : 'Invite'}
						</Button>
					</Dialog.Footer>
				</form>
			{/if}
		</Dialog.Content>
	</Dialog.Root>

	<Dialog.Root bind:open={linkOpen}>
		<Dialog.Content class="max-w-md">
			<Dialog.Header>
				<Dialog.Title>New invite link</Dialog.Title>
			</Dialog.Header>
			{#if shownLink}
				<ShownOnce label={shownLink.label} link={shownLink.link} />
				<Dialog.Footer><Dialog.Close>Done</Dialog.Close></Dialog.Footer>
			{:else}
				<form class="grid gap-4" onsubmit={createLink}>
					<div class="grid gap-3 sm:grid-cols-[1fr_8rem]">
						<div class="grid gap-1.5">
							<Label for="link-role"><span {@attach hint(ROLE_HINT)}>Role</span></Label>
							{@render roles('link-role', linkRole, (r) => (linkRole = r))}
						</div>
						<div class="grid gap-1.5">
							<Label for="link-uses">
								<span {@attach hint('How many people can join with it, 1 to 1000')}>Uses</span>
							</Label>
							<Input id="link-uses" type="number" min={1} max={1000} required bind:value={uses} />
						</div>
					</div>
					<FormError error={linkError} />
					<Dialog.Footer>
						<Dialog.Close>Cancel</Dialog.Close>
						<Button type="submit" variant="primary" pending={creating}>Create link</Button>
					</Dialog.Footer>
				</form>
			{/if}
		</Dialog.Content>
	</Dialog.Root>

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
		title="Revoke this invite link?"
		description="Nobody else can join with it. People who already joined keep their role."
		confirmLabel="Revoke link"
		danger
		onconfirm={() =>
			change(() => post(`${path}/invite-links/${closing!.id}/revoke`), 'Invite link revoked.')}
	/>
{/if}
