<script lang="ts">
	import Notice from '#lib/components/Notice.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import { leftOutDifferently, uncountedText, type Uncounted } from '#lib/usage.ts';

	let {
		uncounted,
		cpuUncounted,
		failed = false
	}: { uncounted: Uncounted; cpuUncounted?: Uncounted; failed?: boolean } = $props();
	const left = $derived(uncountedText(uncounted));
	// Both figures leave out the same running, pending and unavailable attempts. Each
	// judges the incomplete ones by its own rule, and this page knows only their
	// counts, so the second notice appears wherever either leaves any out.
	const cpuLeft = $derived(
		cpuUncounted && leftOutDifferently(cpuUncounted, uncounted) ? uncountedText(cpuUncounted) : null
	);
</script>

<!-- What the figures leave out, so a total is never read as complete when it isn't. -->
<div class="grid max-w-2xl gap-2 text-body">
	{#if failed}
		<Notice tone="bad">{m.usage_read_failed()}</Notice>
	{/if}
	{#if left}
		<Notice tone="warn">{left}</Notice>
	{/if}
	{#if cpuLeft}
		<Notice tone="warn">{m.usage_cpu_left_out({ left: cpuLeft })}</Notice>
	{/if}
	<p class="text-muted-foreground">{m.usage_facts()}</p>
	<p class="text-muted-foreground">{m.usage_facts_cpu()}</p>
</div>
