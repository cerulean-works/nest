<script lang="ts">
	import CopyButton from '#lib/components/CopyButton.svelte';
	import Callout from './Callout.svelte';

	interface Props {
		/** What the link is: "Invitation link", "Invite Link". */
		label: string;
		link: string;
		/** A line before the warning, e.g. "Invitation sent to ada@example.org." */
		lead?: string;
	}

	let { label, link, lead }: Props = $props();
</script>

<!-- A secret link the server shows once: copy it now. -->
<Callout tone="warn">
	{#if lead}<p class="mb-1">{lead}</p>{/if}
	<p>
		<strong class="font-medium">{label}.</strong> It’s shown only once: copy it now and share it only
		with the people it’s for.
	</p>
	<div
		class="mt-2 flex items-center gap-1 rounded-md border border-divider bg-background px-2 py-1"
	>
		<input
			readonly
			value={link}
			aria-label={label}
			class="min-w-0 flex-1 bg-transparent font-mono text-[12.5px] outline-none"
			onfocus={(e) => e.currentTarget.select()}
		/>
		<CopyButton text={link} label="Copy {label.toLowerCase()}" />
	</div>
</Callout>
