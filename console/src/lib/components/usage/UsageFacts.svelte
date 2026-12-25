<script lang="ts">
	import Notice from '#lib/components/Notice.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { uncountedText, type Uncounted } from '#lib/usage.ts';

	let { uncounted, failed = false }: { uncounted: Uncounted; failed?: boolean } = $props();
	const left = $derived(uncountedText(uncounted));
</script>

<!-- What the figures leave out, so a total is never read as complete when it isn't. -->
<div class="grid max-w-2xl gap-2 text-body">
	{#if failed}
		<Notice tone="bad">{m.usage_read_failed()}</Notice>
	{/if}
	{#if left}
		<Notice tone="warn">{left}</Notice>
	{/if}
	<p class="text-muted-foreground">{m.usage_facts()}</p>
</div>
