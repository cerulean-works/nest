<script lang="ts">
	import ActionDialog from '#lib/components/ActionDialog.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import type { DirectoryUser } from '#lib/types.ts';
	import { adminChange, nameOf } from './admin.ts';

	interface Props {
		open: boolean;
		user: DirectoryUser;
		/** `grant` makes them a platform administrator; `revoke` removes the role. */
		action: 'grant' | 'revoke';
	}

	let { open = $bindable(), user, action }: Props = $props();

	const name = $derived(nameOf(user));
	const grant = $derived(action === 'grant');
</script>

<!-- No suggested reason: a service-wide role change says why in the admin's own words. -->
<ActionDialog
	bind:open
	title={grant ? m.adminu_role_grant_title() : m.adminu_role_revoke_title()}
	description={grant
		? m.adminu_role_grant_description({ name })
		: m.adminu_role_revoke_description({ name })}
	submit={grant ? m.adminu_make_administrator() : m.adminu_remove_administrator()}
	danger={!grant}
	reason=""
	run={(reason) =>
		adminChange<{ changed: boolean }>(
			`/api/admin/users/${user.id}/platform-admin/${action}`,
			{ reason },
			(r) =>
				r.changed
					? grant
						? m.adminu_role_granted({ name })
						: m.adminu_role_revoked({ name })
					: grant
						? m.adminu_role_already_admin({ name })
						: m.adminu_role_not_admin({ name })
		)}
>
	<div class="grid gap-2 rounded-md border border-divider p-3 text-body" data-testid="role-scope">
		<p class="font-medium">{m.adminu_role_what_changes()}</p>
		{#if grant}
			<p>
				{m.adminu_role_grant_scope()}
			</p>
		{:else}
			<p>
				{m.adminu_role_revoke_scope()}
			</p>
		{/if}
		<p class="font-medium">{m.adminu_role_what_stays()}</p>
		<ul class="list-disc space-y-0.5 pl-5 text-muted-foreground">
			<li>{m.adminu_role_stays_projects()}</li>
			<li>{m.adminu_role_stays_compute()}</li>
			<li>{m.adminu_role_stays_sessions()}</li>
		</ul>
	</div>
</ActionDialog>
