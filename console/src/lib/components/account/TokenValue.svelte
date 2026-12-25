<script lang="ts">
	import { CopyBlock } from '@cerulean-works/ui';
	import { m } from '#lib/paraglide/messages.js';

	let { value }: { value: string } = $props();
</script>

<!-- The token, this once: only its hash is kept, so it can't be shown again. -->
<div class="grid gap-2" data-testid="token-value">
	<CopyBlock text={value} label={m.token_copy()} wrap />
	<p class="text-body">{m.token_shown_once()}</p>
</div>
