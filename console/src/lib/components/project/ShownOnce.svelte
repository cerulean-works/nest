<script lang="ts">
	import { CopyButton, Input } from '@cerulean-works/ui';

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
<div class="grid gap-2 text-body" role="status">
	{#if lead}<p>{lead}</p>{/if}
	<p>
		<strong class="font-medium">{label}.</strong> It’s shown only once: copy it now and share it only
		with the people it’s for.
	</p>
	<div class="flex items-center gap-1">
		<Input
			readonly
			value={link}
			aria-label={label}
			class="font-mono text-small"
			onfocus={(e) => e.currentTarget.select()}
		/>
		<CopyButton text={link} label="Copy {label.toLowerCase()}" />
	</div>
</div>
