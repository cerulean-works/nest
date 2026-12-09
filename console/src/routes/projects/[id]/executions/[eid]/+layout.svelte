<script lang="ts">
	import { page } from '$app/state';
	import type { LayoutProps } from './$types';

	let { children }: LayoutProps = $props();
</script>

<!-- A fresh page for each run: an answer still on its way for the last one, an open cancel
     dialog or a log can never show in, or act on, the next. -->
{#key page.params.eid}
	{@render children()}
{/key}
