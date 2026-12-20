<script lang="ts">
	import { Input, Label } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { calendarDay, day, title } from '#lib/messages.ts';
	import { matchesMember, memberName, supportLabel } from '#lib/projects.ts';
	import type { Member } from '#lib/types.ts';
	import type { Snippet } from 'svelte';

	interface Props {
		members: readonly Member[];
		/** The signed-in user, marked "(you)". */
		me: string;
		/** The row's actions, in a last column; none for a caller who may not change members. */
		actions?: Snippet<[Member]>;
	}

	let { members, me, actions }: Props = $props();

	// Only where the server sent addresses (Owners, Admins, platform support): they alone get the
	// column, the search and the sort by email. For everyone else the field is simply absent.
	const showEmail = $derived(members.some((m) => m.email !== undefined));
	let query = $state('');
	const rows = $derived(showEmail ? members.filter((m) => matchesMember(m, query)) : members);

	const columns = $derived<Column<Member>[]>([
		{ id: 'name', label: 'Member', minWidth: 160, value: (m) => memberName(m), cell: nameCell },
		...(showEmail
			? [
					{
						id: 'email',
						label: 'Email',
						minWidth: 160,
						value: (m: Member) => m.email ?? '',
						cell: emailCell
					}
				]
			: []),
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
		...(actions
			? [{ id: 'actions', label: '', align: 'end' as const, minWidth: 170, cell: actions }]
			: [])
	]);
</script>

{#snippet nameCell(m: Member)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{memberName(m)}</span>
		{#if m.user_id === me}<span class="text-muted-foreground"> (you)</span>{/if}
	</span>
{/snippet}

{#snippet emailCell(m: Member)}
	<span class="min-w-0 truncate" data-cell-hint>{m.email ?? ''}</span>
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

{#if showEmail}
	<div class="mt-6 grid max-w-sm gap-1.5">
		<Label for="member-search">Find a member</Label>
		<Input
			id="member-search"
			type="search"
			autocomplete="off"
			spellcheck="false"
			placeholder="Name or email"
			bind:value={query}
		/>
	</div>
{/if}

<Table class="mt-6" label="Project members" {columns} {rows} key={(m) => m.user_id} />
