<script lang="ts">
	import {
		Button,
		CopyBlock,
		EmptyState,
		FormError,
		hint,
		Input,
		Label,
		Picker,
		toast,
		type PickerFilter,
		type PickerItem
	} from '@cerulean-works/ui';
	import { afterNavigate, goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { get, post, q, SHELL, type Shell } from '#lib/api.ts';
	import { nameOf, revoked } from '#lib/components/admin/admin.ts';
	import Page from '#lib/components/Page.svelte';
	import { describe } from '#lib/messages.ts';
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
	let ownerId = $state<string | null>(null);
	/** Everyone the search has shown, so the chosen id names its person. */
	let people = $state.raw<Record<string, DirectoryUser>>({});
	const owner = $derived(ownerId ? (people[ownerId] ?? null) : null);

	/** The address to send someone who hasn't signed in yet: this Console's own. */
	const signIn = `${location.origin}/console`;

	/**
	 * While the next answer is on its way the Picker narrows the last one: strictly by what is
	 * typed, never typo-tolerant, so Enter can't pick a near name the new text no longer matches.
	 */
	const strict: PickerFilter = (text, label, keywords) =>
		[label, ...keywords].some((s) => s.toLowerCase().includes(text.trim().toLowerCase())) ? 1 : 0;
	/** The text the server last answered, and whether it found nobody: only then is "nobody" said. */
	let answered = $state<{ text: string; none: boolean } | null>(null);

	/** Active people matching the text (disabled ones can't own a project), a few pages at most. */
	async function findPeople(text: string, signal: AbortSignal): Promise<PickerItem[]> {
		const eligible: DirectoryUser[] = [];
		let after: string | null = null;
		for (let pages = 0; pages < 4 && eligible.length < 10; pages++) {
			const page: { users: DirectoryUser[]; next_after: string | null } = await get(
				`/api/admin/users?limit=25&q=${q(text)}${after ? `&after=${q(after)}` : ''}`,
				fetch,
				signal
			);
			eligible.push(...page.users.filter((u) => u.status === 'active'));
			after = page.next_after;
			if (!after) break;
		}
		people = { ...people, ...Object.fromEntries(eligible.map((u) => [u.id, u])) };
		answered = { text: text.trim(), none: !eligible.length };
		const rows: PickerItem[] = eligible.map((u) => ({
			value: u.id,
			label: nameOf(u),
			avatar: { name: nameOf(u) },
			detail: u.display_name ? (u.email ?? undefined) : undefined,
			keywords: u.email ? [u.email] : []
		}));
		// More match than are listed: a row that says so, not one to choose.
		if (after)
			rows.push({ value: '', label: 'More people match: type more of a name', disabled: true });
		return rows;
	}
	let reason = $state('');
	let pending = $state(false);
	let error = $state<string | null>(null);

	/** Said for the admin when they write no reason of their own. */
	const suggested = $derived(owner ? `New project for ${nameOf(owner)}` : 'New project');

	async function onsubmit(e: SubmitEvent) {
		e.preventDefault();
		error = null;
		if (!name.trim()) return (error = 'Give the project a name.');
		if (!owner) return (error = 'Choose its Owner: search for them by name or email.');
		pending = true;
		try {
			const project = await post<AdminProject>('/api/admin/projects', {
				name: name.trim(),
				owner_user_id: owner.id,
				reason: reason.trim() || suggested
			});
			const mine = owner.id === shell.session.user_id;
			// Creating a Project grants no compute: its setup on the next page does, for its members.
			toast.success(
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
	<Page title="New project" breadcrumbs={[{ label: 'Projects', href: resolve('/projects') }]}>
		<EmptyState
			icon="lock"
			title="Only platform administrators can create projects"
			description="Ask a platform administrator to create one for you, or a project’s Owner to invite you."
		>
			{#snippet actions()}
				<Button variant="link" href={resolve('/projects')}>Back to Projects</Button>
			{/snippet}
		</EmptyState>
	</Page>
{:else}
	<Page
		title="New project"
		breadcrumbs={[{ label: 'Projects', href: resolve('/projects') }]}
		width="narrow"
	>
		<form class="grid max-w-lg gap-5" {onsubmit}>
			<div class="grid gap-1.5">
				<Label for="project-name">Project name</Label>
				<Input
					id="project-name"
					bind:value={name}
					maxlength={200}
					autocomplete="off"
					placeholder="e.g. protein-folding"
				/>
			</div>
			<div class="grid gap-1.5">
				<Label>
					<span {@attach hint('They invite everyone else. You join only if you choose yourself.')}>
						Owner
					</span>
				</Label>
				<Picker
					bind:value={ownerId}
					label="Owner"
					placeholder="Search by name or email…"
					items={owner
						? [{ value: owner.id, label: nameOf(owner), avatar: { name: nameOf(owner) } }]
						: []}
					search={findPeople}
					filter={strict}
					minSearch={2}
				>
					{#snippet empty(typed)}
						{#if answered?.none && answered.text === typed}
							<div class="grid gap-1.5 text-body" role="status">
								<p>
									Nobody matching “{typed}” has signed in to Nest yet. Send them this link, then
									search again:
								</p>
								<CopyBlock text={signIn} label="Copy sign-in link" />
							</div>
						{/if}
					{/snippet}
				</Picker>
			</div>
			<div class="grid gap-1.5">
				<Label for="project-reason">Reason</Label>
				<Input
					id="project-reason"
					bind:value={reason}
					maxlength={1000}
					autocomplete="off"
					placeholder={suggested}
				/>
			</div>
			<FormError {error} />
			<div class="flex gap-2">
				<Button type="submit" variant="primary" {pending}>Create project</Button>
				<Button href={back}>Cancel</Button>
			</div>
		</form>
	</Page>
{/if}
