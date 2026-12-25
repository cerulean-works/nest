<script lang="ts">
	import { Input, Label } from '@cerulean-works/ui';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { calendarDay, day } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { roleLabel } from '#lib/components/project/roles.ts';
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
	const showEmail = $derived(members.some((member) => member.email !== undefined));
	let query = $state('');
	const rows = $derived(
		showEmail ? members.filter((member) => matchesMember(member, query)) : members
	);

	const columns = $derived<Column<Member>[]>([
		{
			id: 'name',
			label: m.proj_col_member(),
			minWidth: 160,
			value: (member) => memberName(member),
			cell: nameCell
		},
		...(showEmail
			? [
					{
						id: 'email',
						label: m.common_email(),
						minWidth: 160,
						value: (member: Member) => member.email ?? '',
						cell: emailCell
					}
				]
			: []),
		{ id: 'role', label: m.common_role(), cell: roleCell },
		{
			id: 'added',
			label: m.proj_col_added(),
			from: 'sm',
			align: 'end',
			format: (member) => day(member.created_at)
		},
		// Only where the server sent it (Owners and Admins): a date, never sessions or sign-ins.
		...(members.some((member) => member.last_active_on !== undefined)
			? [
					{
						id: 'active',
						label: m.proj_col_last_active(),
						from: 'md' as const,
						align: 'end' as const,
						format: (member: Member) =>
							member.last_active_on === null ? m.proj_never() : calendarDay(member.last_active_on)
					}
				]
			: []),
		...(actions
			? [{ id: 'actions', label: '', align: 'end' as const, minWidth: 170, cell: actions }]
			: [])
	]);
</script>

{#snippet nameCell(member: Member)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{memberName(member)}</span>
		{#if member.user_id === me}<span class="text-muted-foreground"> {m.proj_you()}</span>{/if}
	</span>
{/snippet}

{#snippet emailCell(member: Member)}
	<span class="min-w-0 truncate" data-cell-hint>{member.email ?? ''}</span>
{/snippet}

{#snippet roleCell(member: Member)}
	<span class="min-w-0 truncate" data-cell-hint>
		{roleLabel(member.role)}
		{#if supportLabel(member.support_expires_at)}
			<span class="text-muted-foreground" data-testid="support-access">
				{supportLabel(member.support_expires_at)}
			</span>
		{/if}
	</span>
{/snippet}

{#if showEmail}
	<div class="mt-6 grid max-w-sm gap-1.5">
		<Label for="member-search">{m.proj_find_member()}</Label>
		<Input
			id="member-search"
			type="search"
			autocomplete="off"
			spellcheck="false"
			placeholder={m.proj_find_member_placeholder()}
			bind:value={query}
		/>
	</div>
{/if}

<Table
	class="mt-6"
	label={m.proj_members_table()}
	{columns}
	{rows}
	key={(member) => member.user_id}
/>
