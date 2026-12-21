<script lang="ts">
	import { CopyBlock } from '@cerulean-works/ui';

	let { value }: { value: string } = $props();
</script>

<!-- The token, this once: only its hash is kept, so it can't be shown again. -->
<div class="grid gap-2" data-testid="token-value">
	<CopyBlock text={value} label="Copy token" wrap />
	<p class="text-small text-muted-foreground">
		Copy it now. Nest keeps only a hash, so it can’t be shown again.
	</p>
</div>
