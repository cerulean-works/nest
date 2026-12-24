<script lang="ts">
	import { Button, EmptyState, FormError, Input, Label, toast } from '@cerulean-works/ui';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { post, SHELL, type Shell } from '#lib/api.ts';
	import { nameOf, revoked } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import PersonPicker from '#lib/components/PersonPicker.svelte';
	import { describe } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import type { AdminProject, DirectoryUser } from '#lib/types.ts';

	// Only platform administrators may create Projects: the server enforces it on submit, and the
	// page offers nothing to anyone else, nor to an admin whose role has just been removed.
	const shell = $derived(page.data.shell as Shell);
	const admin = $derived(shell.admin);

	// Cancel returns to the list it was opened from: Platform > All projects, or Projects.
	let back = $state(resolve('/projects'));
	afterNavigate(({ from }) => {
		if (from?.route.id === '/admin') back = resolve('/admin');
	});

	let name = $state('');
	let owner = $state<DirectoryUser | null>(null);
	let reason = $state('');
	/** The reason as suggested, until the admin types their own. */
	let edited = $state(false);
	let pending = $state(false);
	let error = $state<string | null>(null);

	const suggested = $derived(
		owner ? m.proj_new_reason_for({ owner: nameOf(owner) }) : m.proj_new_reason()
	);
	$effect(() => {
		if (!edited) reason = suggested;
	});

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		error = null;
		if (!name.trim()) return (error = m.proj_new_name_required());
		if (!owner) return (error = m.proj_new_owner_required());
		if (!reason.trim()) return (error = m.common_reason_required());
		pending = true;
		try {
			const project = await post<AdminProject>('/api/admin/projects', {
				name: name.trim(),
				owner_user_id: owner.id,
				reason: reason.trim()
			});
			const mine = owner.id === shell.session.user_id;
			// Creating a Project grants no compute: its setup on the next page does, for its members.
			toast.success(
				mine
					? m.proj_new_created_mine({ project: project.name })
					: m.proj_new_created_for({ project: project.name, owner: nameOf(owner) })
			);
			// The sidebar's Projects list shows it only when the caller is now its Owner.
			await invalidate(SHELL);
			await goto(resolve('/admin/projects/[id]', { id: project.id }));
		} catch (failure) {
			if (!revoked(failure)) error = describe(failure);
		} finally {
			pending = false;
		}
	}
</script>

{#if !admin}
	<Page
		title={m.nav_new_project()}
		breadcrumbs={[{ label: m.nav_projects(), href: resolve('/projects') }]}
	>
		<EmptyState
			icon="lock"
			title={m.proj_new_admins_only()}
			description={m.proj_new_admins_only_help()}
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/projects')}>{m.proj_back_to_projects()}</Button>
			{/snippet}
		</EmptyState>
	</Page>
{:else}
	<Page
		title={m.nav_new_project()}
		breadcrumbs={[{ label: m.nav_projects(), href: resolve('/projects') }]}
		width="narrow"
	>
		<p class="max-w-xl text-muted-foreground">
			{m.proj_new_intro()}
		</p>
		<form class="mt-6 grid max-w-lg gap-5" {onsubmit}>
			<div class="grid gap-1.5">
				<Label for="project-name">{m.proj_new_name()}</Label>
				<Input
					id="project-name"
					bind:value={name}
					maxlength={200}
					autocomplete="off"
					placeholder={m.proj_new_name_placeholder()}
				/>
				<p class="text-small text-muted-foreground">
					{m.proj_new_name_hint()}
				</p>
			</div>
			<PersonPicker id="project-owner" label={m.role_owner()} bind:value={owner} />
			<div class="grid gap-1.5">
				<Label for="project-reason">{m.common_reason()}</Label>
				<Input
					id="project-reason"
					bind:value={reason}
					oninput={() => (edited = true)}
					maxlength={1000}
					autocomplete="off"
				/>
				<p class="text-small text-muted-foreground">
					{m.proj_reason_hint()}
				</p>
			</div>
			<FormError {error} />
			<div class="flex gap-2">
				<Button type="submit" variant="primary" {pending}>{m.proj_new_create()}</Button>
				<Button href={back}>{m.common_cancel()}</Button>
			</div>
		</form>
	</Page>
{/if}
