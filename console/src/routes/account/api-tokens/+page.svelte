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
	import { labelOf } from '#lib/projects.ts';
	import { pageActions } from '#lib/page-actions.svelte.ts';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();

	const shell = $derived(data.shell as Shell);
	const tokens = $derived([...data.tokens].sort(byState));
	const projectName = (id: string) => {
		const p = shell.projects.find((x) => x.id === id);
		return p ? labelOf(p, shell.projects) : undefined;
	};

	const COLUMNS: Column<ApiToken>[] = [
		{ id: 'name', label: 'Token', minWidth: 110, cell: nameCell },
		{
			id: 'access',
			label: 'Access',
			from: 'md',
			minWidth: 140,
			cell: accessCell
		},
		{ id: 'state', label: 'Status', width: 90, cell: stateCell },
		{
			id: 'used',
			label: 'Last used',
			from: 'sm',
			width: 130,
			format: (t) => (t.last_used_at ? short(t.last_used_at) : t.state === 'active' ? 'Never' : '—')
		},
		{
			id: 'expires',
			label: 'Expires',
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
	pageActions(
		() => 'API tokens',
		() => [
			{ id: 'new-token', label: 'New token', icon: 'plus', keys: 'C', run: () => (creating = true) }
		]
	);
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
				aria-label="Rotate {t.name}"
				onclick={() => {
					acting = t;
					rotateOpen = true;
				}}>Rotate</Button
			>
			<Button
				size="xs"
				variant="ghost"
				class="text-destructive"
				aria-label="Revoke {t.name}"
				onclick={() => {
					acting = t;
					revokeOpen = true;
				}}>Revoke</Button
			>
		</span>
	{/if}
{/snippet}

<Page title="API tokens" breadcrumbs={[{ label: 'Account' }]}>
	{#snippet actions()}
		<Button size="sm" variant="primary" icon="plus" onclick={() => (creating = true)}>
			New token
		</Button>
	{/snippet}
	<Table label="Your API tokens" columns={COLUMNS} rows={tokens} key={(t) => t.id}>
		{#snippet empty()}
			<EmptyState
				icon="key-round"
				title="No API tokens"
				description="A token lets a service read GPU usage you can see."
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
		title="Revoke {acting.name}?"
		description="Services using it are refused from their next request. This can’t be undone."
		submit="Revoke token"
		danger
		run={() =>
			change(() => post(`/api/account/api-tokens/${q(acting!.id)}/revoke`), 'Token revoked.')}
	/>
{/if}
