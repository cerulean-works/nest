<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Placeholder from '#lib/components/Placeholder.svelte';
	import { labelOf, MANAGERS } from '#lib/projects.ts';

	interface Props {
		/** The Project's page: its members, invitations or activity. */
		view: 'members' | 'invitations' | 'activity';
	}

	let { view }: Props = $props();

	const TITLES = { members: 'Members', invitations: 'Invitations', activity: 'Activity' };
	const id = $derived(page.params.id!);
	const shell = $derived(page.data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === id));
	// The sidebar's rule: invitations and activity are the Project's managers' only.
	const allowed = $derived(!!project && (view === 'members' || MANAGERS.includes(project.role)));
</script>

<!-- A Project the caller can't see reads as missing, as the server answers it; a page their role
     doesn't open says so, with no way to it. -->
{#if !project}
	<Placeholder
		title="Project not available"
		lead="It doesn’t exist, or you no longer have access to it."
		legacy={null}
	/>
{:else}
	<Placeholder
		title={TITLES[view]}
		trail={[{ label: labelOf(project, shell.projects), href: resolve('/projects/[id]', { id }) }]}
		lead={allowed ? undefined : 'Only the Project’s Owner and Admins can see this.'}
		legacy={allowed ? `#/projects/${id}${view === 'members' ? '' : `/${view}`}` : null}
	/>
{/if}
