<script lang="ts">
	import { untrack } from 'svelte';
	import { page } from '$app/state';
	import { resolve } from '$app/paths';
	import { m } from '#lib/paraglide/messages.js';
	import { recent } from '#lib/recent.svelte.ts';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();

	// Remembered for the command menu's Recent, once the page has read the user.
	$effect(() => {
		const u = page.data.user as {
			id: string;
			display_name: string | null;
			email: string | null;
		} | null;
		if (u)
			untrack(() =>
				recent.record({
					href: resolve('/admin/users/[id]', { id: u.id }),
					label: u.display_name || u.email || m.nav_unnamed_user(),
					kind: 'user'
				})
			);
	});
</script>

<!-- A fresh page for each ID: SvelteKit would otherwise reuse the page when another one opens,
     and an open dialog, a pending form or a one-time link could act on, or show in, the wrong one. -->
{#key page.params.id}
	{@render children()}
{/key}
