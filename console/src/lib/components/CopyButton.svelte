<script lang="ts">
	import CheckIcon from '@lucide/svelte/icons/check';
	import CopyIcon from '@lucide/svelte/icons/copy';
	import type { ClassValue } from 'svelte/elements';
	import { Button } from '#lib/components/ui/button/index.js';
	import { hint } from '#lib/hint.svelte.ts';
	import { notify } from '#lib/notify.svelte.ts';

	interface Props {
		text: string;
		/** The button's name, e.g. "Copy sign-in link". */
		label?: string;
		class?: ClassValue;
	}

	let { text, label = 'Copy', class: className }: Props = $props();

	let copied = $state(false);
	let timer: ReturnType<typeof setTimeout> | undefined;

	async function copy() {
		try {
			await navigator.clipboard.writeText(text);
		} catch {
			// No clipboard (plain http away from localhost): say what to copy instead.
			notify(`Copy it by hand: ${text}`, 'bad');
			return;
		}
		copied = true;
		clearTimeout(timer);
		timer = setTimeout(() => (copied = false), 1500);
	}
</script>

<Button
	variant="ghost"
	size="icon-sm"
	class={[copied ? 'text-state-finished' : 'text-muted-foreground', className]}
	aria-label={copied ? 'Copied' : label}
	{@attach hint(copied ? 'Copied' : label)}
	onclick={copy}
>
	{#if copied}<CheckIcon />{:else}<CopyIcon />{/if}
</Button>
