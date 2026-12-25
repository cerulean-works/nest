<script lang="ts">
	import { Label, Textarea } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';

	interface Props {
		id: string;
		/** What's typed or pasted: any number of addresses. */
		text: string;
	}

	let { id, text = $bindable() }: Props = $props();
</script>

<div class="grid gap-1.5">
	<Label for={id}>{m.invite_emails()}</Label>
	<Textarea
		{id}
		rows={2}
		aria-describedby="{id}-hint"
		autocomplete="off"
		spellcheck="false"
		placeholder={m.invite_emails_placeholder()}
		bind:value={text}
	/>
	<p id="{id}-hint" class="text-small text-muted-foreground">
		{m.invite_emails_hint()}
	</p>
</div>
