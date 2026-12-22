<script lang="ts">
	import { Button, Dialog, FormError, hint, Input, Label, Select } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { ApiError, post, q } from '#lib/api.ts';
	import { change } from '#lib/change.ts';
	import { title } from '#lib/messages.ts';
	import { ROLE_HINT, ROLE_OPTIONS } from './roles.ts';
	import ShownOnce from './ShownOnce.svelte';

	interface Props {
		open: boolean;
		/** The Project's ID. */
		project: string;
	}

	let { open = $bindable(), project }: Props = $props();
	const path = $derived(`/api/projects/${q(project)}`);

	// Adding someone who has signed in, by their email; anyone else gets an invitation.
	let email = $state('');
	let role = $state('member');
	let adding = $state(false);
	let error = $state<string | null>(null);
	/** The address nobody has signed in with yet: offer an invitation instead. */
	let unknown = $state<string | null>(null);
	let issued = $state<{ link: string; emailed: boolean; email: string } | null>(null);

	// Each opening starts empty: a link shown once is never shown again.
	let wasOpen = false;
	$effect(() => {
		if (open && !wasOpen) {
			email = '';
			error = null;
			unknown = null;
			issued = null;
		}
		wasOpen = open;
	});

	async function add(ev: SubmitEvent) {
		ev.preventDefault();
		const address = email.trim();
		adding = true;
		error = null;
		unknown = null;
		try {
			await change(() => post(`${path}/members`, { email: address, role }), `${address} added.`);
			open = false;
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
			else error = (failure as Error).message;
		} finally {
			adding = false;
		}
	}

	async function inviteInstead() {
		// The offer is for the address it was made for, never a different one typed since.
		if (!unknown || unknown !== email.trim()) return;
		const address = unknown;
		adding = true;
		error = null;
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
		} catch (failure) {
			error = (failure as Error).message;
		} finally {
			adding = false;
		}
	}
</script>

<Dialog.Root bind:open>
	<Dialog.Content class="max-h-[calc(100dvh-2rem)] max-w-lg overflow-y-auto">
		<Dialog.Header>
			<Dialog.Title>Add a member</Dialog.Title>
		</Dialog.Header>
		{#if issued}
			<ShownOnce
				label="Invitation link"
				link={issued.link}
				lead={issued.emailed
					? `Invitation emailed to ${issued.email}.`
					: `Invitation created for ${issued.email}. Send them this link.`}
			/>
			<Dialog.Footer>
				<Dialog.Close>Done</Dialog.Close>
			</Dialog.Footer>
		{:else}
			<form class="grid gap-4" onsubmit={add}>
				<div class="grid gap-3 sm:grid-cols-[1fr_9rem]">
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
						<Label for="add-role"><span {@attach hint(ROLE_HINT)}>Role</span></Label>
						<Select.Root type="single" bind:value={role} items={ROLE_OPTIONS}>
							<Select.Trigger id="add-role" class="w-full" />
							<Select.Content>
								{#each ROLE_OPTIONS as r (r.value)}<Select.Item
										value={r.value}
										label={r.label}
									/>{/each}
							</Select.Content>
						</Select.Root>
					</div>
				</div>
				<FormError {error} />
				{#if unknown}
					<p class="text-body" role="status">
						Nobody with that email has signed in to Nest yet. Invite {unknown} instead: they join as
						{title(role)} when they sign in with that address.
					</p>
				{/if}
				<Dialog.Footer>
					<Button
						variant="link"
						class="mr-auto"
						href={resolve('/projects/[id]/invitations', { id: project })}
						onclick={() => (open = false)}>Invite several people</Button
					>
					<Dialog.Close>Cancel</Dialog.Close>
					{#if unknown}
						<Button variant="primary" pending={adding} onclick={inviteInstead}>
							Send an invitation instead
						</Button>
					{:else}
						<Button type="submit" variant="primary" pending={adding}>Add member</Button>
					{/if}
				</Dialog.Footer>
			</form>
		{/if}
	</Dialog.Content>
</Dialog.Root>
