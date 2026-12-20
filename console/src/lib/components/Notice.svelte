<script lang="ts">
	import { StateMark } from '@cerulean-works/ui';
	import type { Snippet } from 'svelte';

	interface Props {
		tone?: 'ok' | 'warn' | 'bad' | 'plain';
		children: Snippet;
		class?: string;
	}

	let { tone = 'plain', children, class: className }: Props = $props();

	const MARK = {
		ok: { state: 'finished', label: 'Ready' },
		warn: { state: 'preempting', label: 'Warning' },
		bad: { state: 'failed', label: 'Error' },
		plain: { state: 'idle', label: 'Note' }
	} as const;
</script>

<!-- A note in the page's flow: what's missing, what happened, what to do next. The shared library
     has no such part, and its StateMark cuts what doesn't fit on one line; this is read whole. -->
<div
	class={['flex items-start gap-1.5 text-body', className]}
	role={tone === 'bad' ? 'alert' : undefined}
>
	<StateMark state={MARK[tone].state} label={MARK[tone].label} dot class="my-1" />
	<div class="min-w-0 flex-1">{@render children()}</div>
</div>
