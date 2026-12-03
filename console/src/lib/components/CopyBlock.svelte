<script lang="ts">
	import CopyButton from './CopyButton.svelte';

	interface Props {
		/** What the block is, for its copy button and screen readers. */
		label: string;
		lines: string[];
	}

	let { label, lines }: Props = $props();
	const text = $derived(lines.join('\n'));
</script>

<!-- A command or file to copy: monospace on the muted plane, its copy button at the corner. -->
<div class="group/code relative rounded-md border border-divider bg-muted/60">
	<!-- Focusable so a long line scrolls from the keyboard. -->
	<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
	<pre
		class="overflow-x-auto px-3 py-2.5 pr-11 font-mono text-[12.5px] leading-[1.6]"
		tabindex="0"
		aria-label={label}><code>{text}</code></pre>
	<CopyButton {text} label="Copy: {label}" class="absolute top-1 right-1" />
</div>
