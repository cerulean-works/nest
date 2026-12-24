<script lang="ts">
	import { Button, EmptyState, hint, StateMark } from '@cerulean-works/ui';
	import { post, q, type Shell } from '#lib/api.ts';
	import { byState, reach, stateOf, tail, type ApiToken } from '#lib/api-tokens.ts';
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import CreateTokenDialog from '#lib/components/account/CreateTokenDialog.svelte';
	import RotateTokenDialog from '#lib/components/account/RotateTokenDialog.svelte';
	import Page from '#lib/components/Page.svelte';
	import Table, { type Column } from '#lib/components/Table.svelte';
	import { change } from '#lib/change.ts';
	import { day, short } from '#lib/messages.ts';
	import { m } from '#lib/paraglide/messages.js';
	import { labelOf } from '#lib/projects.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const tokens = $derived([...data.tokens].sort(byState));
	const projectName = (id: string) => {
		const p = shell.projects.find((x) => x.id === id);
		return p ? labelOf(p, shell.projects) : undefined;
	};

	const COLUMNS: Column<ApiToken>[] = [
		{ id: 'name', label: m.token_col_token(), minWidth: 110, cell: nameCell },
		{
			id: 'access',
			label: m.token_col_access(),
			from: 'md',
			minWidth: 140,
			cell: accessCell
		},
		{ id: 'state', label: m.token_col_status(), width: 90, cell: stateCell },
		{
			id: 'used',
			label: m.token_col_last_used(),
			from: 'sm',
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
		{ id: 'actions', label: '', align: 'end', minWidth: 112, cell: actions }
	];

	let creating = $state(false);
	let acting = $state<ApiToken | null>(null);
	let rotateOpen = $state(false);
	let revokeOpen = $state(false);
</script>

{#snippet nameCell(t: ApiToken)}
	<span
		class={['min-w-0 truncate', t.state !== 'active' && 'text-muted-foreground']}
		data-cell-hint
	>
		<span class={[t.state === 'active' && 'font-medium']}>{t.name}</span>
		<span class="font-mono text-small text-muted-foreground max-sm:hidden">…{tail(t)}</span>
	</span>
{/snippet}

{#snippet accessCell(t: ApiToken)}
	<span class="min-w-0 truncate text-muted-foreground" data-cell-hint>{reach(t, projectName)}</span>
{/snippet}

{#snippet stateCell(t: ApiToken)}
	{@const s = stateOf(t)}
	<span {@attach hint(s.detail)}><StateMark state={s.tone} label={s.text} /></span>
{/snippet}

{#snippet actions(t: ApiToken)}
	{#if t.state === 'active'}
		<span class="flex gap-1">
			<Button
				size="xs"
				variant="ghost"
				aria-label={m.token_rotate_name({ name: t.name })}
				onclick={() => {
					acting = t;
					rotateOpen = true;
				}}>{m.token_rotate()}</Button
			>
			<Button
				size="xs"
				variant="ghost"
				class="text-destructive"
				aria-label={m.token_revoke_name({ name: t.name })}
				onclick={() => {
					acting = t;
					revokeOpen = true;
				}}>{m.token_revoke()}</Button
			>
		</span>
	{/if}
{/snippet}

<Page title={m.nav_api_tokens()} breadcrumbs={[{ label: m.token_account() }]}>
	{#snippet actions()}
		<Button size="sm" variant="primary" icon="plus" onclick={() => (creating = true)}>
			{m.token_new()}
		</Button>
	{/snippet}
	<Table label={m.token_yours()} columns={COLUMNS} rows={tokens} key={(t) => t.id}>
		{#snippet empty()}
			<EmptyState
				icon="key-round"
				title={m.token_empty()}
				description={m.token_empty_text()}
				class="py-8"
			/>
		{/snippet}
	</Table>
</Page>

<CreateTokenDialog bind:open={creating} projects={shell.projects} admin={shell.admin} />
{#if acting}
	<RotateTokenDialog bind:open={rotateOpen} token={acting} />
	<ActionDialog
		bind:open={revokeOpen}
		title={m.token_revoke_title({ name: acting.name })}
		description={m.token_revoke_text()}
		submit={m.token_revoke_submit()}
		danger
		run={() =>
			change(() => post(`/api/account/api-tokens/${q(acting!.id)}/revoke`), m.token_revoked_done())}
	/>
{/if}
