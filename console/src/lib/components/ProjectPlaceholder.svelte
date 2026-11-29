<script lang="ts">
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import Placeholder from '#lib/components/Placeholder.svelte';
	import { labelOf } from '#lib/projects.ts';

	interface Props {
		/** The Project's page: its members, invitations or activity. */
		view: 'members' | 'invitations' | 'activity';
	}

	let { view }: Props = $props();

	const TITLES = { members: 'Members', invitations: 'Invitations', activity: 'Activity' };
	const id = $derived(page.params.id!);
	const shell = $derived(page.data.shell as Shell);
	const project = $derived(shell.projects.find((p) => p.id === id));
</script>

<!-- A Project the caller can't see reads as missing, as the server answers it. -->
<Placeholder
	title={project ? TITLES[view] : 'Project not available'}
	trail={project
		? [{ label: labelOf(project, shell.projects), href: resolve('/projects/[id]', { id }) }]
		: []}
	legacy="#/projects/{id}{view === 'members' ? '' : `/${view}`}"
/>
