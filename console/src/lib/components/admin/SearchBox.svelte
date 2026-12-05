<script lang="ts">
	import SearchIcon from '@lucide/svelte/icons/search';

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
	<label for={id} class="text-[13px] font-medium">{label}</label>
	<div class="relative">
		<SearchIcon
			class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
			aria-hidden="true"
		/>
		<input
			{id}
			type="search"
			autocomplete="off"
			spellcheck="false"
			{placeholder}
			class="h-8 w-full rounded-md border border-input bg-transparent pr-2.5 pl-8 text-[13px] outline-none placeholder:text-faint focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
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
