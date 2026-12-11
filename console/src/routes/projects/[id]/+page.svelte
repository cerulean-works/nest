<script lang="ts">
	import { goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, SHELL, type Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import ConfirmDialog from '#lib/components/ConfirmDialog.svelte';
	import CopyButton from '#lib/components/CopyButton.svelte';
	import DataTable, { type Column } from '#lib/components/DataTable.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import Section from '#lib/components/Section.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import Callout from '#lib/components/project/Callout.svelte';
	import { eligibility } from '#lib/components/project/eligibility.ts';
	import { rememberProject } from '#lib/components/project/load.ts';
	import NativeSelect from '#lib/components/project/NativeSelect.svelte';
	import { ROLE_HINT, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import { change } from '#lib/change.ts';
	import { describe, INELIGIBLE, title, when, day } from '#lib/messages.ts';
	import { notify } from '#lib/notify.svelte.ts';
	import { labelOf, MANAGERS, supportLabel } from '#lib/projects.ts';
	import type { Member } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const me = $derived(shell.session.user_id);
	const read = $derived(data.read);
	const project = $derived(read.ok ? read.value[0] : null);
	const members = $derived(read.ok ? read.value[1].members : []);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const owner = $derived(members.find((m) => m.role === 'owner'));
	const label = $derived(
		project
			? labelOf({ id: project.id, name: project.name, role: project.role ?? '' }, shell.projects)
			: ''
	);
	const e = $derived(eligibility(data.connect, data.id));
	const path = $derived(`/api/projects/${q(data.id)}`);
	const nameOf = (m: Member) => m.display_name || 'Unnamed user';

	// Connect offers the last Project opened here first.
	$effect(() => {
		if (read.ok) rememberProject(me, data.id);
	});

	// Changing a role and removing someone: one dialog each, for the member picked.
	let target = $state<Member | null>(null);
	let roleOpen = $state(false);
	let newRole = $state('member');
	let removeOpen = $state(false);
	let leaveOpen = $state(false);

	function changeRole(m: Member) {
		target = m;
		newRole = m.role;
		roleOpen = true;
	}
	function remove(m: Member) {
		target = m;
		removeOpen = true;
	}

	// Adding someone who has signed in, by their email; anyone else gets an invitation.
	let email = $state('');
	let role = $state('member');
	let adding = $state(false);
	let addError = $state<string | null>(null);
	/** The address nobody has signed in with yet: offer an invitation instead. */
	let unknown = $state<string | null>(null);
	let issued = $state<{ link: string; emailed: boolean; email: string } | null>(null);

	async function add(ev: SubmitEvent) {
		ev.preventDefault();
		const address = email.trim();
		adding = true;
		addError = null;
		unknown = null;
		issued = null;
		try {
			await change(() => post(`${path}/members`, { email: address, role }), `${address} added.`);
			email = '';
		} catch (failure) {
			const cause = (failure as Error).cause;
			// A server before stage 2 knows only user IDs and answers invalid_request: the
			// invitation is the way in there too.
			if (
				cause instanceof ApiError &&
				(cause.code === 'no_account_for_email' || cause.code === 'invalid_request')
			)
				// Only while the field still holds that address: an edit since makes it stale.
				unknown = email.trim() === address ? address : null;
			else addError = (failure as Error).message;
		} finally {
			adding = false;
		}
	}

	async function inviteInstead() {
		// The offer is for the address it was made for, never a different one typed since.
		if (!unknown || unknown !== email.trim()) return;
		const address = unknown;
		adding = true;
		addError = null;
		try {
			const r = await change(
				() =>
					post<{ link: string; emailed: boolean }>(`${path}/invitations`, {
						email: address,
						role,
						send_email: true
					}),
				(r) => (r.emailed ? 'Invitation sent.' : 'Invitation created.')
			);
			issued = { link: r.link, emailed: r.emailed, email: address };
			unknown = null;
			email = '';
		} catch (failure) {
			addError = (failure as Error).message;
		} finally {
			adding = false;
		}
	}

	async function leave() {
		try {
			await post(`${path}/members/${q(me)}/remove`);
		} catch (failure) {
			throw new Error(describe(failure), { cause: failure });
		}
		notify('You left the Project.');
		await invalidate(SHELL);
		await goto(resolve('/projects'));
	}

	const COLUMNS = $derived<Column[]>([
		{ id: 'name', label: 'Member', fill: true },
		{ id: 'role', label: 'Role' },
		{ id: 'added', label: 'Added', align: 'end', from: 'sm' },
		...(manager ? [{ id: 'actions', label: 'Actions', quiet: true, align: 'end' as const }] : [])
	]);
</script>

{#if !read.ok}
	<Unavailable why={read.why} />
{:else if project}
	<Page title="Members" trail={[{ label, href: resolve('/projects/[id]', { id: data.id }) }]}>
		<dl class="grid grid-cols-[max-content_1fr] gap-x-6 gap-y-1.5 text-[13px]">
			<dt class="text-muted-foreground">Owner</dt>
			<dd>{owner ? nameOf(owner) : '—'}</dd>
			<dt class="text-muted-foreground">Your role</dt>
			<dd>{title(project.role ?? '')}</dd>
			<dt class="text-muted-foreground">Created</dt>
			<dd>{when(project.created_at)}</dd>
			<dt class="text-muted-foreground">Project ID</dt>
			<dd class="flex items-center gap-1">
				<span class="font-mono text-[12px] text-muted-foreground">{project.id}</span>
				<CopyButton text={project.id} label="Copy Project ID" />
			</dd>
		</dl>

		{#if e.known && !e.eligible}
			<div class="mt-5">
				<Callout tone="warn">
					<p class="font-medium">Running work here still needs:</p>
					<ul class="mt-1 list-disc pl-5">
						{#each e.reasons as r (r)}<li>{INELIGIBLE[r] ?? 'A requirement is missing.'}</li>{/each}
					</ul>
				</Callout>
			</div>
		{/if}

		<Section title="Members ({members.length})" id="members-h">
			<DataTable
				label="Project members"
				columns={COLUMNS}
				rows={members}
				key={(m: Member) => m.user_id}
			>
				{#snippet cell(m: Member, col: string)}
					{#if col === 'name'}
						<span class="font-medium">{nameOf(m)}</span>
						{#if m.user_id === me}<span class="text-muted-foreground"> (you)</span>{/if}
					{:else if col === 'role'}
						{title(m.role)}
						{#if supportLabel(m.support_expires_at)}
							<span class="block text-xs text-muted-foreground" data-testid="support-access"
								>{supportLabel(m.support_expires_at)}</span
							>
						{/if}
					{:else if col === 'added'}
						{day(m.created_at)}
					{:else if m.role !== 'owner' && m.user_id !== me}
						<span class="inline-flex gap-1">
							<Button
								size="xs"
								variant="ghost"
								aria-label="Change role of {nameOf(m)}"
								onclick={() => changeRole(m)}>Change role</Button
							>
							<Button
								size="xs"
								variant="ghost"
								class="text-destructive"
								aria-label="Remove {nameOf(m)}"
								onclick={() => remove(m)}>Remove</Button
							>
						</span>
					{/if}
				{/snippet}
			</DataTable>
		</Section>

		{#if manager}
			<Section
				title="Add a member"
				lead="Add someone who has signed in to Nest by their email. Anyone else gets an invitation."
				id="add-h"
			>
				<form class="grid gap-3" onsubmit={add}>
					<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
						<div class="grid gap-1.5">
							<label for="add-email" class="text-[13px] font-medium">Email</label>
							<Input
								id="add-email"
								type="email"
								required
								autocomplete="off"
								spellcheck="false"
								placeholder="ada@example.org"
								bind:value={email}
								oninput={() => (unknown = null)}
							/>
						</div>
						<div class="grid gap-1.5">
							<label for="add-role" class="text-[13px] font-medium">Role</label>
							<NativeSelect id="add-role" bind:value={role} options={ROLE_OPTIONS} />
						</div>
					</div>
					<p class="text-xs text-muted-foreground">{ROLE_HINT}</p>
					<FormError error={addError} />
					{#if unknown}
						<Callout>
							<p>Nobody with that email has signed in to Nest yet.</p>
							<p class="mt-1 text-muted-foreground">
								Send {unknown} an invitation instead: they join as {title(role)} when they sign in with
								that address.
							</p>
							<div class="mt-2">
								<Button size="sm" type="button" pending={adding} onclick={inviteInstead}
									>Send an invitation instead</Button
								>
							</div>
						</Callout>
					{/if}
					{#if issued}
						<ShownOnce
							label="Invitation link"
							link={issued.link}
							lead={issued.emailed
								? `Invitation emailed to ${issued.email}.`
								: `Invitation created for ${issued.email}. Send them this link.`}
						/>
					{/if}
					<div>
						<Button type="submit" pending={adding && !unknown}>Add member</Button>
					</div>
				</form>
				<p class="mt-3 text-[13px] text-muted-foreground">
					To invite several people or share a link, use
					<a
						href={resolve('/projects/[id]/invitations', { id: data.id })}
						class="text-link underline-offset-3 hover:underline">Invitations</a
					>.
				</p>
			</Section>
		{:else}
			<p class="mt-6 text-[13px] text-muted-foreground">
				Only the Project’s Owner and Admins can manage its members and invitations.
			</p>
		{/if}

		{#if project.role && project.role !== 'owner'}
			<Section
				title="Leave this Project"
				lead="You lose access to the Project and can rejoin only with a new invitation."
				id="leave-h"
			>
				<Button variant="destructive" onclick={() => (leaveOpen = true)}>Leave Project</Button>
			</Section>
		{/if}
	</Page>

	<ActionDialog
		bind:open={roleOpen}
		title="Change {target ? nameOf(target) : ''}’s role"
		description="The new role takes effect at once. No role grants HPC access by itself."
		submit="Change role"
		ready={!!target && newRole !== target.role}
		run={() =>
			change(
				() => post(`${path}/members/${q(target!.user_id)}/role`, { role: newRole }),
				`${nameOf(target!)} is now ${title(newRole)}.`
			)}
	>
		<div class="grid gap-1.5">
			<label for="new-role" class="text-[13px] font-medium">Role</label>
			<NativeSelect id="new-role" bind:value={newRole} options={ROLE_OPTIONS} />
			<p class="text-xs text-muted-foreground">{ROLE_HINT}</p>
		</div>
	</ActionDialog>

	<ConfirmDialog
		bind:open={removeOpen}
		title="Remove {target ? nameOf(target) : ''}?"
		description="{target
			? nameOf(target)
			: 'They'} lose access to {project.name} at once, including running work in it. You can invite them again later."
		confirm="Remove member"
		run={() =>
			change(() => post(`${path}/members/${q(target!.user_id)}/remove`), 'Member removed.')}
	/>

	<ConfirmDialog
		bind:open={leaveOpen}
		title="Leave {project.name}?"
		description="You’ll lose access to it, including running work in it."
		confirm="Leave Project"
		run={leave}
	/>
{/if}
