<script lang="ts">
	import type { Snippet } from 'svelte';

	interface Props {
		title: string;
		/** One or two lines under the title: what this section is for. */
		lead?: string;
		/** At the title's right: the section's action. */
		action?: Snippet;
		children: Snippet;
		id?: string;
	}

	let { title, lead, action, children, id }: Props = $props();
</script>

<!-- Flock's settings section: a 13px title over a hairline, then the content. -->
<section class="mt-9 first:mt-0" aria-labelledby={id}>
	<div class="flex items-end gap-3 border-b border-divider pb-2">
		<div class="min-w-0 flex-1">
			<h2 {id} class="text-[14px] font-medium">{title}</h2>
			{#if lead}<p class="mt-0.5 text-[13px] text-muted-foreground">{lead}</p>{/if}
		</div>
		{#if action}<div class="flex flex-none items-center gap-2">{@render action()}</div>{/if}
	</div>
	<div class="pt-3">{@render children()}</div>
</section>
