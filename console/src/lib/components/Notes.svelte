<script lang="ts">
	import XIcon from '@lucide/svelte/icons/x';
	import { dismiss, notes } from '#lib/notify.svelte.ts';
</script>

<!-- After a change: what happened, at the foot of the window; read out by screen readers. -->
<div
	class="pointer-events-none fixed right-4 bottom-4 z-50 flex w-[min(24rem,calc(100vw-2rem))] flex-col gap-2"
	role="status"
	aria-live="polite"
>
	{#each notes as note (note.id)}
		<div
			class={[
				'pointer-events-auto flex items-start gap-2 rounded-lg border bg-popover px-3 py-2.5 text-[13px] text-popover-foreground shadow-md',
				note.tone === 'bad' ? 'border-destructive/40' : 'border-border'
			]}
		>
			<p class={['min-w-0 flex-1', note.tone === 'bad' && 'text-destructive']}>{note.text}</p>
			<button
				type="button"
				class="-mr-1 grid size-5 flex-none place-items-center rounded-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
				aria-label="Dismiss"
				onclick={() => dismiss(note.id)}
			>
				<XIcon class="size-3.5" />
			</button>
		</div>
	{/each}
</div>
