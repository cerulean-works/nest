<script lang="ts">
	import { Button } from '@cerulean-works/ui';
	import Notice from '#lib/components/Notice.svelte';
	import { m } from '#lib/paraglide/messages.js';
	import {
		cpuUncountedText,
		leftOutDifferently,
		uncountedText,
		type Uncounted
	} from '#lib/usage.ts';

	let {
		uncounted,
		cpuUncounted,
		failed = false,
		stale = false,
		retry
	}: {
		uncounted: Uncounted;
		cpuUncounted?: Uncounted;
		failed?: boolean;
		/** The figures are from the range shown before the one picked. */
		stale?: boolean;
		/** Reads the range picked again. */
		retry?: () => void;
	} = $props();
	const left = $derived(uncountedText(uncounted));
	// Both figures leave out the same running, pending and unavailable attempts. Each
	// judges the incomplete ones by its own rule, and this page knows only their
	// counts, so the second notice appears wherever either leaves any out.
	const apart = $derived(!!cpuUncounted && leftOutDifferently(cpuUncounted, uncounted));
	const cpuLeft = $derived(cpuUncounted ? cpuUncountedText(cpuUncounted, uncounted) : null);
</script>

<!-- What the figures leave out, so a total is never read as complete when it isn't. -->
<div class="grid max-w-2xl gap-2 text-body">
	{#if stale}
		<Notice tone="warn">{m.usage_figures_old()}</Notice>
	{/if}
	{#if failed}
		<Notice tone="bad">
			<p>{m.usage_read_failed()}</p>
			{#if retry}
				<Button size="sm" class="mt-2" onclick={retry}>{m.common_try_again()}</Button>
			{/if}
		</Notice>
	{/if}
	{#if left}
		<Notice tone="warn">{apart ? m.usage_gpu_left_out({ left }) : left}</Notice>
	{/if}
	{#if cpuLeft}
		<Notice tone="warn">{m.usage_cpu_left_out({ left: cpuLeft })}</Notice>
	{/if}
	<p class="text-muted-foreground">{m.usage_facts()}</p>
	<p class="text-muted-foreground">{m.usage_facts_cpu()}</p>
</div>
