<script lang="ts">
	import { Button, EmptyState, StateMark } from '@cerulean-works/ui';
	import { resolve } from '$app/paths';
	import { q } from '#lib/api.ts';
	import { byState, SCOPES, stateOf, type AdminApiToken } from '#lib/api-tokens.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { adminChange, nameOf } from '#lib/components/admin/admin.ts';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { day, when } from '#lib/messages.ts';

	interface Props {
		tokens: AdminApiToken[];
		label: string;
		/** Name each token's owner: off on the owner's own page. */
		owners?: boolean;
	}

	let { tokens, label, owners = true }: Props = $props();

	const rows = $derived([...tokens].sort(byState));
	const access = (t: AdminApiToken) =>
		`${t.scopes.map((s) => SCOPES[s] ?? s).join(', ')} · ${
			t.all_projects
				? 'all Projects'
				: `${t.project_ids.length} Project${t.project_ids.length === 1 ? '' : 's'}`
		}`;

	const columns = $derived<Column<AdminApiToken>[]>([
		{ id: 'name', label: 'Token', minWidth: 200, cell: nameCell },
		...(owners
			? [{ id: 'owner', label: 'Owner', from: 'sm', width: 180, cell: ownerCell } as const]
			: []),
		{ id: 'state', label: 'Status', from: 'md', width: 130, cell: stateCell },
		{
			id: 'used',
			label: 'Last used',
			from: 'md',
			width: 130,
			format: (t) => (t.last_used_at ? when(t.last_used_at) : 'Never')
		},
		{
			id: 'expires',
			label: 'Expires',
			from: 'sm',
			align: 'end',
			width: 110,
			format: (t) => day(t.expires_at)
		},
		{ id: 'actions', label: '', align: 'end', minWidth: 80, cell: actions }
	]);

	let acting = $state<AdminApiToken | null>(null);
	let open = $state(false);
</script>

{#snippet nameCell(t: AdminApiToken)}
	<span class="min-w-0 truncate" data-cell-hint>
		<span class="font-medium">{t.name}</span>
		<span class="text-muted-foreground">
			<span class="font-mono text-small">{t.prefix}…</span> · {access(t)}
		</span>
	</span>
{/snippet}

{#snippet ownerCell(t: AdminApiToken)}
	<a class="min-w-0 truncate hover:underline" href={resolve('/admin/users/[id]', { id: t.user_id })}
		>{nameOf(t.owner)}</a
	>
{/snippet}

{#snippet stateCell(t: AdminApiToken)}
	{@const s = stateOf(t)}
	<StateMark state={s.tone} label={s.text} />
{/snippet}

{#snippet actions(t: AdminApiToken)}
	{#if t.state === 'active'}
		<Button
			size="xs"
			variant="ghost"
			class="text-destructive"
			aria-label="Revoke {t.name} of {nameOf(t.owner)}"
			onclick={() => {
				acting = t;
				open = true;
			}}>Revoke</Button
		>
	{/if}
{/snippet}

<Table {label} {columns} {rows} key={(t) => t.id}>
	{#snippet empty()}<EmptyState title="No API tokens" class="py-4" />{/snippet}
</Table>

<ActionDialog
	bind:open
	title="Revoke {acting?.name ?? 'this token'}?"
	description="Services using it are refused from their next request. Its owner can make a new one."
	submit="Revoke token"
	danger
	reason=""
	run={(reason) =>
		adminChange(`/api/admin/api-tokens/${q(acting!.id)}/revoke`, { reason }, 'Token revoked.')}
/>
