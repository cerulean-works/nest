<script lang="ts">
	import { Icon, Input, Label } from '@cerulean-works/ui';

	interface Props {
		/** The field's visible label. */
		label: string;
		placeholder: string;
		/** Called with the trimmed text, a moment after typing stops. */
		onsearch: (text: string) => void;
		id: string;
	}

	let { label, placeholder, onsearch, id }: Props = $props();

	let text = $state('');
	let timer: ReturnType<typeof setTimeout> | undefined;

	function oninput() {
		clearTimeout(timer);
		timer = setTimeout(() => onsearch(text.trim()), 250);
	}
</script>

<div class="grid max-w-sm gap-1.5">
	<Label for={id}>{label}</Label>
	<div class="relative">
		<Icon
			name="search"
			size="sm"
			class="pointer-events-none absolute top-1/2 left-2.5 -translate-y-1/2 text-muted-foreground"
		/>
		<Input
			{id}
			type="search"
			autocomplete="off"
			spellcheck="false"
			{placeholder}
			class="pl-8"
			bind:value={text}
			{oninput}
			onkeydown={(e) => {
				if (e.key === 'Enter') {
					e.preventDefault();
					clearTimeout(timer);
					onsearch(text.trim());
				}
			}}
		/>
	</div>
</div>
