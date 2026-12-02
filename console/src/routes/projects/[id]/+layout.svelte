<script lang="ts">
	import { untrack } from 'svelte';
	import { page } from '$app/state';
	import type { Shell } from '#lib/api.ts';
	import { resolve } from '$app/paths';
	import { recent } from '#lib/recent.svelte.ts';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// Remembered for the command menu's Recent, once the server has shown the Project.
	$effect(() => {
		const shell = page.data.shell as Shell | null;
		const p = shell?.projects.find((x) => x.id === page.params.id);
		if (p)
			untrack(() =>
				recent.record({
					href: resolve('/projects/[id]', { id: p.id }),
					label: p.name,
					kind: 'project'
				})
			);
	});
</script>

<!-- A fresh page for each ID: SvelteKit would otherwise reuse the page when another one opens,
     and an open dialog, a pending form or a one-time link could act on, or show in, the wrong one. -->
{#key page.params.id}
	{@render children()}
{/key}
