<script lang="ts">
	import { renderLog } from '#lib/ansi.ts';
	import { logHighlight } from '#lib/log-view.svelte.ts';

	interface Props {
		/** The log as read, escape sequences and all. */
		text: string;
		/** The accessible name. */
		name: string;
		/** Mute Nest's own lines: the worker log. */
		platform?: boolean;
		height?: string;
	}

	// A line's end, kept as text in the preformatted block.
	const NL = '\n';

	let { text, name, platform = false, height = 'max-h-128' }: Props = $props();

	const lines = $derived(
		renderLog(text, { highlight: logHighlight.on, platform: logHighlight.on && platform })
	);
</script>

<!-- Text nodes and class names only, never markup: Svelte escapes every span. Focusable, so the
keyboard scrolls it (WCAG 2.1.1). -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
<pre
	class={[
		'w-full overflow-auto rounded-md bg-card p-3 font-mono text-small leading-[1.5] break-words whitespace-pre-wrap',
		height
	]}
	tabindex="0"
	aria-label={name}>{#each lines as line, i (i)}<span
			class={line.kind === 'platform' ? 'text-muted-foreground' : undefined}
			>{#each line.spans as span, j (j)}{#if span.cls}<span class={span.cls}>{span.text}</span
					>{:else}{span.text}{/if}{/each}</span
		>{NL}{/each}</pre>
