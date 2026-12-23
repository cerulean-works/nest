<script lang="ts">
	interface Props {
		/** A message whose inputs are code: each is shown as `<code>`, never as markup. */
		// eslint-disable-next-line @typescript-eslint/no-explicit-any -- any message's own inputs
		message: (inputs: any) => string;
		/** Each input's code, by the message's input name. */
		code: Record<string, string>;
		/** Plain text inputs, shown as written. */
		values?: Record<string, string>;
		codeClass?: string;
		/** `span` for a value set apart by its class only, such as a name in medium weight. */
		as?: 'code' | 'span';
	}

	let {
		message,
		code,
		values = {},
		codeClass = 'font-mono text-small',
		as = 'code'
	}: Props = $props();

	// Each code input goes in as a marker no translation contains, and comes out as a part of its
	// own: the sentence's word order stays the translation's.
	const parts = $derived(
		message({
			...values,
			...Object.fromEntries(Object.keys(code).map((name) => [name, `\u0001${name}\u0002`]))
			// eslint-disable-next-line no-control-regex -- the markers are control characters on purpose
		}).split(/\u0001(\w+)\u0002/)
	);
</script>

<!-- Text nodes only: the odd parts are code inputs' names. -->
{#each parts as part, i (i)}{#if i % 2}<svelte:element this={as} class={codeClass}
			>{code[part]}</svelte:element
		>{:else}{part}{/if}{/each}
