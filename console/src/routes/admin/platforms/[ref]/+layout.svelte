<script lang="ts">
	import { page } from '$app/state';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();
</script>

<!-- A fresh page for each Platform: a refresh result or error never carries over to another. -->
{#key page.params.ref}
	{@render children()}
{/key}
