<script lang="ts">
	import ActionDialog from '#lib/components/ActionDialog.svelte';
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
	title={grant ? 'Make platform administrator?' : 'Remove platform administrator?'}
	description={grant
		? `${name} will be able to administer this whole Nest from their next request, without signing in again.`
		: `${name} will lose administration of this Nest from their next request. They stay signed in.`}
	submit={grant ? 'Make administrator' : 'Remove administrator'}
	danger={!grant}
	reason=""
	run={(reason) =>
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
>
	<div class="grid gap-2 rounded-md border border-divider p-3 text-[13px]" data-testid="role-scope">
		<p class="font-medium">What this changes</p>
		{#if grant}
			<p>
				A platform administrator manages Nest itself: the user directory, creating Projects for
				others, Platform grants, Slurm account links, Provider approvals, the audit log and other
				administrators’ roles.
			</p>
		{:else}
			<p>
				They can no longer use Platform pages or administration routes. Requests already open in
				their browser are refused at the next one.
			</p>
		{/if}
		<p class="font-medium">What it doesn’t change</p>
		<ul class="list-disc space-y-0.5 pl-5 text-muted-foreground">
			<li>Their Projects and their role in each (Owner, Admin, Member or Viewer).</li>
			<li>
				Compute access: no HPC Platform, Slurm account, Provider approval or HPC identity is granted
				or taken away.
			</li>
			<li>Their sessions, CLI sign-ins and any service principals.</li>
		</ul>
	</div>
</ActionDialog>
