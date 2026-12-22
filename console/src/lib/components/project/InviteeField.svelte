<script lang="ts">
	import { Label, Textarea } from '@cerulean-works/ui';

	interface Props {
		id: string;
		/** What's typed or pasted: any number of addresses. */
		text: string;
	}

	let { id, text = $bindable() }: Props = $props();
</script>

<div class="grid gap-1.5">
	<Label for={id}>Emails</Label>
	<Textarea
		{id}
		rows={2}
		autocomplete="off"
		spellcheck="false"
		placeholder="ada@example.org, grace@example.org"
		bind:value={text}
	/>
</div>
