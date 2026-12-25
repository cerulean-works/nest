<script lang="ts">
	import { Button, EmptyState, hint, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { q } from '#lib/api.ts';
	import { byState, reach, stateOf, tail, type AdminApiToken } from '#lib/api-tokens.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { adminChange, nameOf } from '#lib/components/admin/admin.ts';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, short } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';

	interface Props {
		tokens: AdminApiToken[];
		label: string;
		/** Name each token's owner: off on the owner's own page. */
		owners?: boolean;
	}

	let { tokens, label, owners = true }: Props = $props();

	const rows = $derived([...tokens].sort(byState));

	const columns = $derived<Column<AdminApiToken>[]>([
		{ id: 'name', label: m.token_col_token(), minWidth: 110, width: 200, cell: nameCell },
		...(owners
			? [
					{
						id: 'owner',
						label: m.token_col_owner(),
						from: 'sm',
						width: 150,
						cell: ownerCell
					} as const
				]
			: []),
		{ id: 'access', label: m.token_col_access(), from: 'lg', minWidth: 200, cell: accessCell },
		{ id: 'state', label: m.token_col_status(), width: 90, cell: stateCell },
		{
			id: 'used',
			label: m.token_col_last_used(),
			from: 'md',
			width: 130,
			format: (t) =>
				t.last_used_at ? short(t.last_used_at) : t.state === 'active' ? m.token_never() : '—'
		},
		{
			id: 'expires',
			label: m.token_col_expires(),
			from: 'md',
			align: 'end',
			width: 110,
			format: (t) => (t.state === 'revoked' ? '—' : day(t.expires_at))
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: actions }
	]);

	let acting = $state<AdminApiToken | null>(null);
	let open = $state(false);
</script>

{#snippet nameCell(t: AdminApiToken)}
	<span
		class={['min-w-0 truncate', t.state !== 'active' && 'text-muted-foreground']}
		data-cell-hint
	>
		<span class={[t.state === 'active' && 'font-medium']}>{t.name}</span>
		<span class="font-mono text-small text-muted-foreground max-sm:hidden">…{tail(t)}</span>
	</span>
{/snippet}

{#snippet accessCell(t: AdminApiToken)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{reach(t)}</span>
{/snippet}

{#snippet ownerCell(t: AdminApiToken)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/users/[id]', { id: t.user_id })}
		>{nameOf(t.owner)}</a
	>
{/snippet}

{#snippet stateCell(t: AdminApiToken)}
	{@const s = stateOf(t)}
	<span {@attach hint(s.detail)}><StateMark state={s.tone} label={s.text} /></span>
{/snippet}

{#snippet actions(t: AdminApiToken)}
	{#if t.state === 'active'}
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label={m.token_revoke_name_of({ name: t.name, owner: nameOf(t.owner) })}
			onclick={() => {
				acting = t;
				open = true;
			}}>{m.token_revoke()}</Button
		>
	{/if}
{/snippet}

<Table {label} {columns} {rows} key={(t) => t.id}>
	{#snippet empty()}<EmptyState title={m.token_empty()} class="py-4" />{/snippet}
</Table>

<ActionDialog
	bind:open
	title={acting
		? m.token_revoke_owner_title({ owner: nameOf(acting.owner), name: acting.name })
		: m.token_revoke_this_title()}
	description={m.token_revoke_admin_text()}
	submit={m.token_revoke_submit()}
	danger
	reason=""
	run={(reason) =>
		adminChange(
			`/api/admin/api-tokens/${q(acting!.id)}/revoke`,
			{ reason },
			m.token_revoked_done()
		)}
/>
