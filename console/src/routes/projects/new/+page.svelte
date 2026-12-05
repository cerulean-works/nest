<script lang="ts">
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { post, SHELL, type Shell } from '#lib/api.ts';
	import { nameOf, revoked } from '#lib/components/admin/admin.ts';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import FormError from '#lib/components/FormError.svelte';
	import Page from '#lib/components/Page.svelte';
	import PersonPicker from '#lib/components/PersonPicker.svelte';
	import { Button } from '#lib/components/ui/button/index.js';
	import { Input } from '#lib/components/ui/input/index.js';
	import { Label } from '#lib/components/ui/label/index.js';
	import { describe } from '#lib/messages.ts';
	import { notify } from '#lib/notify.svelte.ts';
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

	const suggested = $derived(owner ? `New Project for ${nameOf(owner)}` : 'New Project');
	$effect(() => {
		if (!edited) reason = suggested;
	});

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		error = null;
		if (!name.trim()) return (error = 'Give the Project a name.');
		if (!owner) return (error = 'Choose its Owner: search for them by name or email.');
		if (!reason.trim()) return (error = 'Say why: the reason goes into the security audit log.');
		pending = true;
		try {
			const project = await post<AdminProject>('/api/admin/projects', {
				name: name.trim(),
				owner_user_id: owner.id,
				reason: reason.trim()
			});
			const mine = owner.id === shell.session.user_id;
			// Creating a Project grants no compute: its setup on the next page does, for its members.
			notify(
				mine
					? `Created ${project.name}. You’re its Owner. Finish its setup below so its members can run work.`
					: `Created ${project.name} for ${nameOf(owner)}. You aren’t a member, and nobody can run work in it until you finish its setup below.`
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
	<Page title="New project" trail={[{ label: 'Projects', href: resolve('/projects') }]}>
		<EmptyState variant="onboarding" title="Only platform administrators can create Projects">
			{#snippet lead()}
				Ask a platform administrator to create one for you, or a Project’s Owner to invite you.
			{/snippet}
			{#snippet actions()}
				<a href={resolve('/projects')} class="text-link underline-offset-3 hover:underline"
					>Back to Projects</a
				>
			{/snippet}
		</EmptyState>
	</Page>
{:else}
	<Page
		title="New project"
		trail={[{ label: 'Projects', href: resolve('/projects') }]}
		width="narrow"
	>
		<p class="max-w-[36rem] text-[13px] text-muted-foreground">
			A Project groups the people who run work together. You choose its Owner, who then invites
			everyone else. Unless you name yourself, you don’t become a member. Creating a Project gives
			nobody compute access: its members can run work only once you finish its setup on the next
			page.
		</p>
		<form class="mt-6 grid max-w-[32rem] gap-5" {onsubmit}>
			<div class="grid gap-1.5">
				<Label for="project-name">Project name</Label>
				<Input
					id="project-name"
					bind:value={name}
					maxlength={200}
					autocomplete="off"
					placeholder="e.g. protein-folding"
				/>
				<p class="text-xs text-muted-foreground">
					What its members will see. You can have two with the same name.
				</p>
			</div>
			<PersonPicker id="project-owner" label="Owner" bind:value={owner} />
			<div class="grid gap-1.5">
				<Label for="project-reason">Reason</Label>
				<Input
					id="project-reason"
					bind:value={reason}
					oninput={() => (edited = true)}
					maxlength={1000}
					autocomplete="off"
				/>
				<p class="text-xs text-muted-foreground">
					Saved in the security audit log with your name. Edit it if there’s more to say.
				</p>
			</div>
			<FormError {error} />
			<div class="flex gap-2">
				<Button type="submit" {pending}>Create project</Button>
				<Button variant="outline" href={back}>Cancel</Button>
			</div>
		</form>
	</Page>
{/if}
