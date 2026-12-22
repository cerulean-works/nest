<script lang="ts">
	import {
		Button,
		ConfirmDialog,
		DropdownMenu,
		hint,
		Label,
		Select,
		toast
	} from '@cerulean-works/ui';
	import { goto, invalidate } from '$app/navigation';
	import { resolve } from '$app/paths';
	import { post, q, SHELL, type Shell } from '#lib/api.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import Notice from '#lib/components/Notice.svelte';
	import Page from '#lib/components/Page.svelte';
	import ToolbarSearch from '#lib/components/ToolbarSearch.svelte';
	import { pageActions } from '#lib/page-actions.svelte.ts';
	import AddMemberDialog from '#lib/components/project/AddMemberDialog.svelte';
	import { eligibility, status } from '#lib/components/project/eligibility.ts';
	import { rememberProject } from '#lib/components/project/load.ts';
	import { ROLE_HINT, ROLE_OPTIONS } from '#lib/components/project/roles.ts';
	import Unavailable from '#lib/components/project/Unavailable.svelte';
	import MembersTable from '#lib/components/project/MembersTable.svelte';
	import { change } from '#lib/change.ts';
	import { day, describe, title } from '#lib/messages.ts';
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
	const owner = $derived(members.find((m) => m.role === 'owner'));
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

	function changeRole(m: Member) {
		target = m;
		newRole = m.role;
		roleOpen = true;
	}
	function remove(m: Member) {
		target = m;
		removeOpen = true;
	}

	let addOpen = $state(false);
	let query = $state('');

	pageActions(
		() => label,
		() => [
			...(manager
				? [
						{
							id: 'add-member',
							label: 'Add member',
							icon: 'user-plus' as const,
							keys: 'C',
							run: () => (addOpen = true)
						}
					]
				: []),
			{ id: 'copy-id', label: 'Copy project ID', icon: 'copy', run: copyId },
			...(project?.role && project.role !== 'owner'
				? [
						{
							id: 'leave',
							label: 'Leave project…',
							icon: 'log-out' as const,
							run: () => (leaveOpen = true)
						}
					]
				: [])
		]
	);

	async function copyId() {
		await navigator.clipboard.writeText(data.id);
		toast.success('Project ID copied.');
	}

	async function leave() {
		try {
			await post(`${path}/members/${q(me)}/remove`);
		} catch (failure) {
			throw new Error(describe(failure), { cause: failure });
		}
		toast.success('You left the project.');
		await invalidate(SHELL);
		await goto(resolve('/projects'));
	}
</script>

{#snippet actionsCell(m: Member)}
	{#if m.role !== 'owner' && m.user_id !== me}
		<!-- Shown on the row's hover or focus: one control per row, never a column of red buttons. -->
		<DropdownMenu.Root>
			<DropdownMenu.Trigger
				variant="ghost"
				size="icon-xs"
				icon="ellipsis"
				class="opacity-0 group-hover/row:opacity-100 focus-visible:opacity-100 aria-expanded:opacity-100 pointer-coarse:opacity-100"
				aria-label="Actions for {nameOf(m)}"
			/>
			<DropdownMenu.Content align="end" class="min-w-44">
				<DropdownMenu.Item icon="user-cog" onSelect={() => changeRole(m)}
					>Change role…</DropdownMenu.Item
				>
				<DropdownMenu.Separator />
				<DropdownMenu.Item icon="user-minus" variant="destructive" onSelect={() => remove(m)}
					>Remove from project…</DropdownMenu.Item
				>
			</DropdownMenu.Content>
		</DropdownMenu.Root>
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

{#snippet search()}
	<ToolbarSearch label="Find a member" bind:value={query} />
{/snippet}

{#if !read.ok}
	<Unavailable why={read.why} />
{:else if project}
	<Page
		title="Members"
		breadcrumbs={[{ label, href: resolve('/projects/[id]', { id: data.id }) }]}
		toolbar={members.some((m) => m.email !== undefined) ? search : undefined}
	>
		{#snippet badges()}
			<span class="text-muted-foreground tabular-nums">
				{members.length}<span class="sr-only">&nbsp;members</span>
			</span>
		{/snippet}
		{#snippet actions()}
			{#if manager}
				<Button variant="primary" size="bar" icon="plus" onclick={() => (addOpen = true)}>
					Add member
				</Button>
			{/if}
			<DropdownMenu.Root>
				<DropdownMenu.Trigger
					variant="quiet"
					size="icon-sm"
					icon="ellipsis"
					aria-label="Project actions"
				/>
				<DropdownMenu.Content align="end" class="min-w-56">
					<DropdownMenu.Item icon="copy" onSelect={copyId}>Copy project ID</DropdownMenu.Item>
					<DropdownMenu.Item disabled icon="calendar">
						Created {day(project.created_at)}{owner ? ` for ${nameOf(owner)}` : ''}
					</DropdownMenu.Item>
					{#if project.role && project.role !== 'owner'}
						<DropdownMenu.Separator />
						<DropdownMenu.Item
							icon="log-out"
							variant="destructive"
							onSelect={() => (leaveOpen = true)}>Leave project…</DropdownMenu.Item
						>
					{/if}
				</DropdownMenu.Content>
			</DropdownMenu.Root>
		{/snippet}

		{#if e.known && !e.eligible}
			<Notice tone="warn" class="mb-4">
				Can’t run here yet: {status(e).text.replace(/^Needs/, 'needs')}.
				{#if shell.admin}
					<a
						class="text-link underline-offset-4 hover:underline"
						href={resolve('/admin/projects/[id]', { id: data.id })}>Set it up</a
					>
				{:else}
					A platform administrator sets it up.
				{/if}
			</Notice>
		{/if}

		<MembersTable {members} {me} {query} actions={manager ? actionsCell : undefined} />
	</Page>

	{#if manager}<AddMemberDialog bind:open={addOpen} project={data.id} />{/if}

	<ActionDialog
		bind:open={roleOpen}
		title="Change {target ? nameOf(target) : ''}’s role"
		submit="Change role"
		ready={!!target && newRole !== target.role}
		run={() =>
			change(
				() => post(`${path}/members/${q(target!.user_id)}/role`, { role: newRole }),
				`${nameOf(target!)} is now ${title(newRole)}.`
			)}
	>
		<div class="grid gap-1.5">
			<Label for="new-role"><span {@attach hint(ROLE_HINT)}>Role</span></Label>
			{@render roles('new-role', newRole, (r) => (newRole = r))}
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
		confirmLabel="Leave project"
		danger
		onconfirm={leave}
	/>
{/if}
