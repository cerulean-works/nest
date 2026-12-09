<script lang="ts">
	interface Props {
		id: string;
		/** What's typed or pasted: any number of addresses. */
		text: string;
	}

	let { id, text = $bindable() }: Props = $props();
</script>

<div class="grid gap-1.5">
	<label for={id} class="text-[13px] font-medium">Emails</label>
	<textarea
		{id}
		rows="2"
		aria-describedby="{id}-hint"
		autocomplete="off"
		spellcheck="false"
		placeholder="ada@example.org, grace@example.org"
		class="min-h-14 w-full resize-y rounded-md border border-input bg-transparent px-2.5 py-1.5 text-[13px] outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
		bind:value={text}></textarea>
	<p id="{id}-hint" class="text-xs text-muted-foreground">
		Type or paste addresses, separated by commas, spaces or new lines.
	</p>
</div>
