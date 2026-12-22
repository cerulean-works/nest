<script lang="ts">
	import { untrack } from 'svelte';
	import { page } from '$app/state';
	import { resolve } from '$app/paths';
	import { recent } from '#lib/recent.ts';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// Remembered for the command menu's Recent, once the page has read the Project.
	$effect(() => {
		const p = (page.data.access as { project: { id: string; name: string } } | null)?.project;
		if (p)
			untrack(() =>
				recent.record({
					href: resolve('/admin/projects/[id]', { id: p.id }),
					label: p.name,
					icon: 'sliders-horizontal'
				})
			);
	});
</script>

<!-- A fresh page for each ID: SvelteKit would otherwise reuse the page when another one opens,
     and an open dialog, a pending form or a one-time link could act on, or show in, the wrong one. -->
{#key page.params.id}
	{@render children()}
{/key}
