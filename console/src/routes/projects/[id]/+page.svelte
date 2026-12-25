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
	import { roleHint, roleLabel, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import ShownOnce from '#lib/components/project/ShownOnce.svelte';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import MembersTable from '#lib/components/project/MembersTable.svelte';
	import { change } from '#lib/change.ts';
	import { describe, ineligible, when } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { gap } from '#lib/i18n.ts';
	import { labelOf, MANAGERS, memberName } from '#lib/projects.ts';
	import type { Member } from '#lib/types.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const me = $derived(shell.session.user_id);
	const read = $derived(data.read);
	const project = $derived(read.ok ? read.value[0] : null);
	const members = $derived(read.ok ? read.value[1].members : []);
	const manager = $derived(!!project?.role && MANAGERS.includes(project.role));
	const owner = $derived(members.find((member) => member.role === 'owner'));
	const label = $derived(
		project
			? labelOf({ id: project.id, name: project.name, role: project.role ?? '' }, shell.projects)
			: ''
	);
	const e = $derived(eligibility(data.connect, data.id));
	const path = $derived(`/api/projects/${q(data.id)}`);
	const nameOf = memberName;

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

	function changeRole(member: Member) {
		target = member;
		newRole = member.role;
		roleOpen = true;
	}
	function remove(member: Member) {
		target = member;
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
			await change(
				() => post(`${path}/members`, { email: address, role }),
				m.proj_member_added({ email: address })
			);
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
				(r) => (r.emailed ? m.invite_sent() : m.invite_created())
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
		toast.success(m.proj_left());
		await invalidate(SHELL);
		await goto(resolve('/projects'));
	}
</script>

{#snippet actionsCell(member: Member)}
	{#if member.role !== 'owner' && member.user_id !== me}
		<Button
			size="xs"
			variant="ghost"
			aria-label={m.proj_change_role_of({ name: nameOf(member) })}
			onclick={() => changeRole(member)}>{m.proj_change_role()}</Button
		>
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label={m.proj_remove_named({ name: nameOf(member) })}
			onclick={() => remove(member)}>{m.common_remove()}</Button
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
	<Page
		title={m.nav_members()}
		breadcrumbs={[{ label, href: resolve('/projects/[id]', { id: data.id }) }]}
	>
		{#snippet badges()}
			<span class="text-muted-foreground tabular-nums">
				{members.length}<span class="sr-only">&nbsp;{m.proj_members_sr()}</span>
			</span>
		{/snippet}
		<Properties label={m.common_project()}>
			<Property label={m.role_owner()} value={owner ? nameOf(owner) : null} />
			<Property label={m.proj_your_role()} value={roleLabel(project.role ?? '')} />
			<Property label={m.common_created()} value={when(project.created_at)} />
			<Property label={m.proj_project_id()} mono>
				{project.id}
				<CopyButton text={project.id} label={m.proj_copy_project_id()} size="icon-xs" />
			</Property>
		</Properties>

		{#if e.known && !e.eligible}
			<div class="mt-4 grid gap-1 text-body">
				<StateMark state="preempting" label={m.proj_still_needs()} />
				<ul class="list-disc pl-8 text-muted-foreground">
					{#each e.reasons as r (r)}<li>{ineligible(r)}</li>{/each}
				</ul>
			</div>
		{/if}

		<MembersTable {members} {me} actions={manager ? actionsCell : undefined} />

		{#if manager}
			<Section title={m.proj_add_member_title()} id="add-h">
				<form class="grid gap-3" onsubmit={add}>
					<div class="grid gap-3 sm:grid-cols-[1fr_10rem]">
						<div class="grid gap-1.5">
							<Label for="add-email">{m.common_email()}</Label>
							<Input
								id="add-email"
								type="email"
								required
								autocomplete="off"
								spellcheck="false"
								placeholder={m.proj_email_placeholder()}
								bind:value={email}
								oninput={() => (unknown = null)}
							/>
						</div>
						<div class="grid gap-1.5">
							<Label for="add-role">{m.common_role()}</Label>
							{@render roles('add-role', role, (r) => (role = r))}
						</div>
					</div>
					<p class="text-small text-muted-foreground">{roleHint()}</p>
					<FormError error={addError} />
					{#if unknown}
						<div class="grid gap-2 text-body" role="status">
							<p>
								{m.proj_unknown_email()}{gap(m.proj_unknown_email())}<span
									class="text-muted-foreground"
									>{m.proj_unknown_invite({ email: unknown, role: roleLabel(role) })}</span
								>
							</p>
							<div>
								<Button size="sm" variant="primary" pending={adding} onclick={inviteInstead}>
									{m.proj_invite_instead()}
								</Button>
							</div>
						</div>
					{/if}
					{#if issued}
						<ShownOnce
							label={m.invite_link_label()}
							link={issued.link}
							lead={issued.emailed
								? m.invite_emailed_to({ email: issued.email })
								: m.proj_invite_created_send({ email: issued.email })}
						/>
					{/if}
					<div>
						<Button type="submit" variant="primary" pending={adding && !unknown}
							>{m.proj_add_member()}</Button
						>
					</div>
				</form>
				<p class="mt-3 text-body text-muted-foreground">
					{m.proj_invite_more_before()}<a
						href={resolve('/projects/[id]/invitations', { id: data.id })}
						class="text-link underline-offset-4 hover:underline">{m.nav_invitations()}</a
					>{m.proj_invite_more_after()}
				</p>
			</Section>
		{:else}
			<p class="mt-6 text-body text-muted-foreground">
				{m.proj_managers_only()}
			</p>
		{/if}

		{#if project.role && project.role !== 'owner'}
			<Section title={m.proj_leave_section()} id="leave-h">
				<Button variant="destructive" onclick={() => (leaveOpen = true)}>{m.proj_leave()}</Button>
			</Section>
		{/if}
	</Page>

	<ActionDialog
		bind:open={roleOpen}
		title={m.proj_change_role_title({ name: target ? nameOf(target) : '' })}
		description={m.proj_change_role_description()}
		submit={m.proj_change_role()}
		ready={!!target && newRole !== target.role}
		run={() =>
			change(
				() => post(`${path}/members/${q(target!.user_id)}/role`, { role: newRole }),
				m.proj_role_changed({ name: nameOf(target!), role: roleLabel(newRole) })
			)}
	>
		<div class="grid gap-1.5">
			<Label for="new-role">{m.common_role()}</Label>
			{@render roles('new-role', newRole, (r) => (newRole = r))}
			<p class="text-small text-muted-foreground">{roleHint()}</p>
		</div>
	</ActionDialog>

	<ConfirmDialog
		bind:open={removeOpen}
		title={m.proj_remove_title({ name: target ? nameOf(target) : '' })}
		description={m.proj_remove_description({
			name: target ? nameOf(target) : m.proj_they(),
			project: project.name
		})}
		confirmLabel={m.proj_remove_member()}
		cancelLabel={m.common_cancel()}
		danger
		onconfirm={() =>
			change(() => post(`${path}/members/${q(target!.user_id)}/remove`), m.proj_member_removed())}
	/>

	<ConfirmDialog
		bind:open={leaveOpen}
		title={m.proj_leave_title({ project: project.name })}
		description={m.proj_leave_description()}
		confirmLabel={m.proj_leave()}
		cancelLabel={m.common_cancel()}
		danger
		onconfirm={leave}
	/>
{/if}
