<script lang="ts">
	import { page } from '$app/state';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();
</script>

<!-- A fresh page for each ID: SvelteKit would otherwise reuse the page when another one opens,
     and an open dialog, a pending form or a one-time link could act on, or show in, the wrong one. -->
{#key page.params.id}
	{@render children()}
{/key}
