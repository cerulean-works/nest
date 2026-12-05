<script lang="ts">
	import type { Snippet } from 'svelte';

	interface Props {
		tone?: 'warn' | 'ok' | 'bad' | 'plain';
		children: Snippet;
	}

	let { tone = 'plain', children }: Props = $props();
</script>

<!-- A note in the page's flow: what's missing, what happened, what to do next. -->
<div
	class={[
		'rounded-md border px-3 py-2.5 text-[13px] leading-[1.45]',
		tone === 'warn' && 'border-state-preempting/40 bg-state-preempting/8',
		tone === 'ok' && 'border-state-finished/40 bg-state-finished/8',
		tone === 'bad' && 'border-destructive/40 bg-destructive/8',
		tone === 'plain' && 'border-divider bg-muted/50'
	]}
	role={tone === 'bad' ? 'alert' : undefined}
>
	{@render children()}
</div>
