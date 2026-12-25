<script lang="ts">
	import { CopyButton, Input } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';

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
		<strong class="font-medium">{m.proj_shown_once_label({ label })}</strong>
		{m.proj_shown_once()}
	</p>
	<div class="flex items-center gap-1">
		<Input
			readonly
			value={link}
			aria-label={label}
			class="font-mono text-small"
			onfocus={(e) => e.currentTarget.select()}
		/>
		<CopyButton text={link} label={m.proj_copy_link({ label: label.toLowerCase() })} />
	</div>
</div>
