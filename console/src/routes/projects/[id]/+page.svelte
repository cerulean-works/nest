<script lang="ts">
	import {
		Button,
		ConfirmDialog,
		CopyButton,
		FormError,
		Input,
		Label,
		Properties,
		Property,
		Section,
		Select,
		StateMark,
		toast
	} from '@cerulean-works/ui';
	import { goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { ApiError, post, q, SHELL, type Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Page from '#lib/components/Page.svelte';
	import { eligibility } from '#lib/components/project/eligibility.ts';
	import { rememberProject } from '#lib/components/project/load.ts';
	import { ROLE_HINT, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import { describe, INELIGIBLE, title, when, day, calendarDay } from '#lib/messages.ts';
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
		toast.success('You left the Project.');
		await invalidate(SHELL);
		await goto(resolve('/projects'));
	}

	// Managers get the row's actions, in a last column with nothing in its header.
	const columns = $derived<Column<Member>[]>([
		{ id: 'name', label: 'Member', minWidth: 160, cell: nameCell },
		{ id: 'role', label: 'Role', cell: roleCell },
		{ id: 'added', label: 'Added', from: 'sm', align: 'end', format: (m) => day(m.created_at) },
		// Only where the server sent it (Owners and Admins): a date, never sessions or sign-ins.
		...(members.some((m) => m.last_active_on !== undefined)
			? [
					{
						id: 'active',
						label: 'Last active',
						from: 'md' as const,
						align: 'end' as const,
						format: (m: Member) =>
							m.last_active_on === null ? 'Never' : calendarDay(m.last_active_on)
					}
				]
			: []),
		...(manager
			? [{ id: 'actions', label: '', align: 'end' as const, minWidth: 170, cell: actionsCell }]
			: [])
	]);
</script>

{#snippet nameCell(m: Member)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{nameOf(m)}</span>
		{#if m.user_id === me}<span class="text-muted-foreground"> (you)</span>{/if}
	</span>
{/snippet}

{#snippet roleCell(m: Member)}
	<span class="min-w-0 truncate" data-cell-hint>
		{title(m.role)}
		{#if supportLabel(m.support_expires_at)}
			<span class="text-muted-foreground" data-testid="support-access">
				{supportLabel(m.support_expires_at)}
			</span>
		{/if}
	</span>
{/snippet}

{#snippet actionsCell(m: Member)}
	{#if m.role !== 'owner' && m.user_id !== me}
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
	{/if}
{/snippet}

{#snippet roles(id: string, value: string, set: (role: string) => void)}
	<Select.Root type="single" bind:value={() => value, set} items={ROLE_OPTIONS}>
		<Select.Trigger {id} class="w-full" />
		<Select.Content>
			{#each ROLE_OPTIONS as r (r.value)}<Select.Item value={r.value} label={r.label} />{/each}
		</Select.Content>
	</Select.Root>
{/snippet}

{#if !read.ok}
	<Unavailable why={read.why} />
{:else if project}
	<Page title="Members" breadcrumbs={[{ label, href: resolve('/projects/[id]', { id: data.id }) }]}>
		{#snippet badges()}
			<span class="text-muted-foreground tabular-nums">
				{members.length}<span class="sr-only">&nbsp;members</span>
			</span>
		{/snippet}
		<Properties label="Project">
			<Property label="Owner" value={owner ? nameOf(owner) : null} />
			<Property label="Your role" value={title(project.role ?? '')} />
			<Property label="Created" value={when(project.created_at)} />
			<Property label="Project ID" mono>
				{project.id}
				<CopyButton text={project.id} label="Copy Project ID" size="icon-xs" />
			</Property>
		</Properties>

		{#if e.known && !e.eligible}
			<div class="mt-4 grid gap-1 text-body">
				<StateMark state="preempting" label="Running work here still needs:" />
				<ul class="list-disc pl-8 text-muted-foreground">
					{#each e.reasons as r (r)}<li>{INELIGIBLE[r] ?? 'A requirement is missing.'}</li>{/each}
				</ul>
			</div>
		{/if}

		<Table class="mt-6" label="Project members" {columns} rows={members} key={(m) => m.user_id} />

		{#if manager}
			<Section title="Add a member" id="add-h">
				<form class="grid gap-3" onsubmit={add}>
					<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
						<div class="grid gap-1.5">
							<Label for="add-email">Email</Label>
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
							<Label for="add-role">Role</Label>
							{@render roles('add-role', role, (r) => (role = r))}
						</div>
					</div>
					<p class="text-small text-muted-foreground">{ROLE_HINT}</p>
					<FormError error={addError} />
					{#if unknown}
						<div class="grid gap-2 text-body" role="status">
							<p>
								Nobody with that email has signed in to Nest yet.
								<span class="text-muted-foreground">
									Send {unknown} an invitation instead: they join as {title(role)} when they sign in with
									that address.
								</span>
							</p>
							<div>
								<Button size="sm" variant="primary" pending={adding} onclick={inviteInstead}>
									Send an invitation instead
								</Button>
							</div>
						</div>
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
						<Button type="submit" variant="primary" pending={adding && !unknown}>Add member</Button>
					</div>
				</form>
				<p class="mt-3 text-body text-muted-foreground">
					To invite several people or share a link, use
					<a
						href={resolve('/projects/[id]/invitations', { id: data.id })}
						class="text-link underline-offset-4 hover:underline">Invitations</a
					>.
				</p>
			</Section>
		{:else}
			<p class="mt-6 text-body text-muted-foreground">
				Only the Project’s Owner and Admins can manage its members and invitations.
			</p>
		{/if}

		{#if project.role && project.role !== 'owner'}
			<Section title="Leave this Project" id="leave-h">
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
			<Label for="new-role">Role</Label>
			{@render roles('new-role', newRole, (r) => (newRole = r))}
			<p class="text-small text-muted-foreground">{ROLE_HINT}</p>
		</div>
	</ActionDialog>

	<ConfirmDialog
		bind:open={removeOpen}
		title="Remove {target ? nameOf(target) : ''}?"
		description="{target
			? nameOf(target)
			: 'They'} lose access to {project.name} at once, including running work in it. You can invite them again later."
		confirmLabel="Remove member"
		danger
		onconfirm={() =>
			change(() => post(`${path}/members/${q(target!.user_id)}/remove`), 'Member removed.')}
	/>

	<ConfirmDialog
		bind:open={leaveOpen}
		title="Leave {project.name}?"
		description="You’ll lose access to it, including running work in it."
		confirmLabel="Leave Project"
		danger
		onconfirm={leave}
	/>
{/if}
