<script lang="ts">
	import type { Snippet } from 'svelte';

	interface Props {
		tone?: 'ok' | 'warn' | 'bad' | 'plain' | 'info';
		children: Snippet;
	}

	let { tone = 'plain', children }: Props = $props();
	const DOT = {
		ok: 'bg-state-finished',
		warn: 'bg-state-preempting',
		bad: 'bg-destructive',
		plain: 'bg-faint',
		info: 'bg-nest'
	};
</script>

<!-- A state as a dot and a word, as Flock's run states. -->
<span class="inline-flex items-center gap-1.5 text-[13px] whitespace-nowrap">
	<span class={['size-1.5 flex-none rounded-full', DOT[tone]]} aria-hidden="true"></span>
	{@render children()}
</span>
