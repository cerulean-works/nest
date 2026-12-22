<script lang="ts">
	import { ConfirmDialog } from '@cerulean-works/ui';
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

	/** What a service-wide role leaves alone, a plain row each. */
	const UNCHANGED = [
		'Their projects and their role in each: unchanged',
		'Compute access (platforms, Slurm accounts, provider approvals): unchanged',
		'Sessions, CLI sign-ins and service principals: unchanged'
	];
	const grant = $derived(action === 'grant');
</script>

<!-- No suggested reason: a service-wide role change says why in the admin's own words. -->
<ConfirmDialog
	bind:open
	title={grant ? 'Make platform administrator?' : 'Remove platform administrator?'}
	description={grant
		? `${name} will administer this whole Nest from their next request: the user directory, projects for others, platform grants, Slurm account links, provider approvals, the audit log and other administrators’ roles.`
		: `${name} will lose administration of this Nest from their next request: platform pages and routes refuse them. They stay signed in.`}
	consequences={UNCHANGED}
	confirmLabel={grant ? 'Make administrator' : 'Remove administrator'}
	danger={!grant}
	reason=""
	onconfirm={(reason) =>
		adminChange<{ changed: boolean }>(
			`/api/admin/users/${user.id}/platform-admin/${action}`,
			{ reason },
			(r) =>
				r.changed
					? grant
						? `${name} is now a platform administrator.`
						: `${name} is no longer a platform administrator.`
					: grant
						? `${name} was already a platform administrator.`
						: `${name} wasn’t a platform administrator.`
		)}
/>
